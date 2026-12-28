"""Emails about problems: what counts, once each, and still working when the share is down."""

from __future__ import annotations

import json
import shutil
from datetime import datetime
from pathlib import Path

import pytest

from service_upload import alerts, notify, web
from service_upload.notify import EmailSettings
from service_upload.pipeline import release
from service_upload.state import StateStore
from tests.test_notify import FORM, FakeSMTP
from tests.test_pipeline import EARLY, SUNDAY, Harness

# test_pipeline's SUNDAY is May 3, 2026, service at 10:30
AFTERNOON = datetime(2026, 5, 3, 14, 31).timestamp()


OFFICE = EmailSettings(
    recipients=("office@church.org",), admin="me@example.com", sender="u@x.org", smtp_host="smtp.x.org"
)


@pytest.fixture
def h(tmp_path):
    h = Harness(tmp_path)
    h.cfg.paths.state_file.parent.mkdir(parents=True, exist_ok=True)
    notify.save(h.cfg, OFFICE)
    return h


def look(h, now=AFTERNOON):
    """One check. Returns the body of the email sent, or None."""
    sent = []
    alerts.check(h.cfg, send=lambda s, m: sent.append(m), now=now)
    assert len(sent) <= 1
    if not sent:
        return None
    assert sent[0]["To"] == "me@example.com" and not sent[0]["Cc"]  # never the distribution list
    return " ".join(sent[0].get_content().split())


def deploy(h, **data):
    h.cfg.paths.state_file.with_name("deploy.json").write_text(json.dumps(data))


def test_a_held_recording_is_reported_once_and_again_if_held_again(h):
    h.add(EARLY)
    h.run()
    h.run()
    assert f"{EARLY} is held" in look(h)
    assert look(h) is None
    release(h.cfg, EARLY, 0.0)
    assert look(h) is None
    StateStore(h.cfg.paths.state_file).update(EARLY, stage="held", reason="again", held_at=5.0)
    assert "again" in look(h)


def test_one_failure_is_not_worth_an_email_but_two_are(h):
    h.render_fails = 2
    h.add(SUNDAY)
    h.run()
    h.run()
    assert look(h) is None
    h.run()
    assert "keeps failing: ffmpeg exploded" in look(h)
    h.run()
    assert h.state(SUNDAY)["stage"] == "done" and look(h) is None


def test_being_offline_is_reported_after_an_hour(h):
    StateStore(h.cfg.paths.state_file).update(SUNDAY, stage="rendered", last_error="no DNS", offline_since=1.0)
    assert look(h) is None
    assert look(h, AFTERNOON + 1800) is None
    assert "YouTube can't be reached" in look(h, AFTERNOON + 3600)


def test_no_recording_by_the_afternoon(h):
    assert look(h, AFTERNOON - 120) is None
    assert "No recording has arrived for the service on Sunday, May 3. Was OBS recording?" in look(h)
    assert look(h, AFTERNOON + 3600) is None


def test_a_missing_recording_is_old_news_two_days_later(h):
    assert look(h, AFTERNOON + 2 * 86400) is None


@pytest.mark.parametrize("seen", [True, False])
def test_a_recording_that_arrived_is_not_missing(h, seen):
    h.add(SUNDAY)
    if seen:  # known to the uploader, and since cleared from the share
        h.run()
        (h.cfg.paths.watch_dir / SUNDAY).unlink()
    assert look(h) is None


def test_a_missing_share_says_so(h):
    shutil.rmtree(h.cfg.paths.watch_dir)
    assert "is the network share up?" in look(h)


def test_a_failed_deploy_is_reported_even_after_the_rollback(h):
    monday = AFTERNOON + 2 * 86400
    deploy(h, status="blocked", message="abc failed and was rolled back", failed_commit="abcdef1234")
    assert "An update (abcdef1) couldn't be installed" in look(h, monday)
    assert look(h, monday) is None
    deploy(h, status="error", message="git fetch failed")
    assert look(h, monday) is None  # usually passes by itself
    assert "git fetch failed" in look(h, monday + 3600)


def test_shorts_that_fail_are_reported(h):
    clip = {"title": "Hope", "status": "draft"}
    shorts = {"a": {**clip, "error": "Upload failed: quota"}, "b": clip}
    data = {"jobs": {SUNDAY: {"status": "failed", "error": "no speech"}}, "shorts": shorts}
    h.cfg.paths.state_file.with_name("shorts.json").write_text(json.dumps(data))
    body = look(h, AFTERNOON + 2 * 86400)
    assert f"Shorts couldn't be made from {SUNDAY}: no speech" in body
    assert body.count("The short 'Hope'") == 1 and "Upload failed: quota" in body


def test_a_link_that_did_not_reach_everyone_is_reported(h):
    store = StateStore(h.cfg.paths.state_file)
    store.update(SUNDAY, stage="done", video_id="v1", title="Sunday Service", email_error="refused office@church.org")
    assert "link to Sunday Service didn't reach everyone: refused office" in look(h)


def test_an_email_that_fails_is_tried_again(h):
    def down(s, m):
        raise OSError("no route")

    with pytest.raises(RuntimeError, match="no route"):
        alerts.check(h.cfg, send=down, now=AFTERNOON)
    assert "No recording" in look(h)


def test_nothing_happens_until_there_is_an_address(h):
    notify.save(h.cfg, EmailSettings())
    assert look(h) is None and not h.cfg.paths.state_file.with_name("alerts.json").exists()


def test_set_up_and_tested_from_the_dashboard(h, monkeypatch):
    monkeypatch.setattr(notify, "SMTP", FakeSMTP)
    FakeSMTP.sent, FakeSMTP.fail = [], None
    app = web.App(h.cfg, "pw")
    form = {**FORM, "enabled": "", "recipients": "", "admin": "me@example.com", "do": "test"}
    msg, err = app.email_action(form)
    assert not err and "me@example.com" in msg
    ((_, mail),) = FakeSMTP.sent
    assert mail["Subject"].startswith("[Test] ") and "nothing is wrong" in mail.get_content()
    assert "Admin email" in app.system_page() and "me@example.com" in app.system_page()


def test_the_alerts_job_does_not_wait_for_the_mounts():
    unit = Path(__file__).resolve().parents[1] / "systemd" / "service-upload-alerts.service"
    assert not any(line.startswith("RequiresMountsFor") for line in unit.read_text().splitlines())
