"""Dashboard and run history, driven by real pipeline runs with ffmpeg and YouTube stubbed."""

from __future__ import annotations

import base64
import json
import logging
import threading
import urllib.error
import urllib.request
from datetime import datetime
from urllib.parse import quote, urlencode

import pytest

from service_upload import pipeline, web
from service_upload.history import History
from service_upload.pipeline import run_once
from service_upload.state import StateStore
from tests.test_pipeline import EARLY, MONDAY, SUNDAY, Harness

WAITING = "2026-05-10 10-14-00.mp4"


@pytest.fixture
def populated(tmp_path):
    """One uploaded, one held, one still waiting, one ignored, with history recorded."""
    h = Harness(tmp_path)
    log = logging.getLogger("service_upload")
    old = log.level
    log.setLevel(logging.INFO)  # so INFO lines reach the history handler
    try:
        h.add(SUNDAY)
        h.add(EARLY)
        h.add("notes.txt")
        for _ in range(2):
            hist = History.for_config(h.cfg)
            run_once(h.cfg, h.deps, hist)
            hist.close()
        h.add(WAITING)
        hist = History.for_config(h.cfg)
        run_once(h.cfg, h.deps, hist)
        hist.close()
    finally:
        log.setLevel(old)
    return h


def history(h):
    return History.for_config(h.cfg)


# --- history recorded by the pipeline ---------------------------------------


def test_runs_and_events_recorded(populated):
    hist = history(populated)
    try:
        runs = hist.runs(include_quiet=True)
        assert len(runs) == 3 and all(r["finished"] for r in runs)
        first, second = runs[-1], runs[-2]
        assert first["stats"] == {"new": 2}
        assert second["stats"] == {"rendered": 1, "uploaded": 1, "done": 1, "held": 1}
        outcomes = [e["outcome"] for e in hist.events_for(SUNDAY)]
        assert outcomes == ["done", "uploaded", "rendered", "new"]
        rendered = next(e for e in hist.events_for(SUNDAY) if e["outcome"] == "rendered")
        assert rendered["data"]["trim_source"] == "audio"
        assert rendered["data"]["detection"]["found"] is True
        assert any("uploading" in line["msg"] for line in hist.logs(second["id"]))
    finally:
        hist.close()


def test_state_keeps_detection_and_timestamps(populated):
    rec = StateStore(populated.cfg.paths.state_file).get(SUNDAY)
    assert rec["detection"]["end_seconds"] == 1100.0
    assert rec["uploaded_at"] >= rec["rendered_at"]
    assert rec["last_error"] is None and rec["attempts"] == 0


def test_quiet_run_is_marked_quiet(populated):
    hist = history(populated)
    try:
        hist.begin_run(365)
        hist.end_run({}, [])
        assert hist.last_run()["quiet"] == 1
        assert hist.runs()[0]["quiet"] == 0  # default listing hides quiet runs
    finally:
        hist.close()


def test_error_recorded_in_run(tmp_path):
    h = Harness(tmp_path)
    h.render_fails = 1
    h.add(SUNDAY)
    for _ in range(2):
        hist = History.for_config(h.cfg)
        run_once(h.cfg, h.deps, hist)
        hist.close()
    hist = History.for_config(h.cfg)
    try:
        last = hist.last_run()
        assert last["stats"]["error"] == 1
        assert "ffmpeg exploded" in last["errors"][0]
        assert hist.recent_errors()[0]["run_id"] == last["id"]
    finally:
        hist.close()


# --- view model -------------------------------------------------------------


def test_recordings_view(populated):
    rows = {r["name"]: r for r in web.recordings(populated.cfg, StateStore(populated.cfg.paths.state_file))}
    assert rows[SUNDAY]["stage"] == "done" and not rows[SUNDAY]["attention"]
    assert rows[EARLY]["stage"] == "held" and rows[EARLY]["attention"]
    assert rows[WAITING]["stage"] == "seen" and rows[WAITING]["active"]
    assert rows["notes.txt"]["stage"] == "ignored"
    order = list(rows)
    assert order[0] == EARLY  # attention first


@pytest.mark.parametrize(("text", "secs"), [("838", 838), ("13:58", 838), ("1:02:05", 3725), ("12.5", 12.5)])
def test_parse_trim(text, secs):
    assert web.parse_trim(text) == secs


@pytest.mark.parametrize("bad", ["", "abc", "1:2:3:4", "-5", "13:5x"])
def test_parse_trim_rejects(bad):
    with pytest.raises(ValueError):
        web.parse_trim(bad)


def test_next_service(populated):
    cfg = populated.cfg
    assert web.next_service(cfg, datetime(2026, 5, 3, 9, 0)) == datetime(2026, 5, 3, 10, 30)
    assert web.next_service(cfg, datetime(2026, 5, 3, 11, 0)) == datetime(2026, 5, 10, 10, 30)
    assert web.next_service(cfg, datetime(2026, 5, 6, 12, 0)) == datetime(2026, 5, 10, 10, 30)


# --- HTTP -------------------------------------------------------------------


class Client:
    def __init__(self, cfg, password=None):
        self.server = web.serve(cfg, "127.0.0.1", 0, password)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def get(self, path, auth=None):
        req = urllib.request.Request(self.base + path)
        if auth:
            req.add_header("Authorization", "Basic " + base64.b64encode(f"x:{auth}".encode()).decode())
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as ex:
            return ex.code, ex.read().decode()

    def post(self, path, form, origin=True):
        req = urllib.request.Request(self.base + path, data=urlencode(form).encode(), method="POST")
        req.add_header("Accept", "application/json")
        if origin:
            req.add_header("Origin", self.base)
        else:
            req.add_header("Origin", "https://evil.example")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as ex:
            return ex.code, ex.read().decode()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def client(populated):
    c = Client(populated.cfg)
    yield c
    c.close()


@pytest.mark.parametrize(
    ("path", "expect"),
    [
        ("/", "Needs attention"),
        ("/recordings", WAITING),
        ("/recordings?show=done", "Sunday Service"),
        ("/recordings?show=attention", EARLY),
        ("/recordings?show=all", "notes.txt"),
        ("/recording?" + urlencode({"name": SUNDAY}, quote_via=quote), "Open in YouTube Studio"),
        ("/runs", "Uploaded"),
        ("/runs?quiet=1", "quiet"),
        ("/runs/2", "uploading"),
        ("/logs", "rendering"),
        ("/logs?level=warning", "held"),
        ("/system", "Checks"),
    ],
)
def test_pages_render(client, path, expect):
    status, body = client.get(path)
    assert status == 200, body[:500]
    assert expect in body
    assert "{{" not in body and "Traceback" not in body


def test_unknown_pages_404(client):
    assert client.get("/nope")[0] == 404
    assert client.get("/runs/999")[0] == 404
    assert client.get("/recording?name=missing.mp4")[0] == 404


def test_status_api(client):
    status, body = client.get("/api/status")
    data = json.loads(body)
    assert status == 200
    assert data["attention"] == 1
    assert data["last"]["id"] == 3


def test_next_run_estimate():
    local = datetime(2026, 12, 7, 16, 15)
    assert web.unix_ts("@1765142100") == 1765142100
    assert web.unix_ts(f"Mon {local} EST") == local.timestamp()
    assert web.unix_ts("Thu 1970-01-01 00:01:00 UTC") == 60
    assert web.unix_ts("n/a") is None and web.unix_ts("") is None

    on = {"ActiveState": "active", "NextElapseUSecRealtime": ""}
    assert web.next_run({**on, "NextElapseUSecRealtime": "@950"}, None, 100) == 950  # systemd knows best
    assert web.next_run(on, None, 1000) == 1800
    assert web.next_run(on, 100, 500) == 900
    assert web.next_run(on, 100, 5000) == 900  # overdue: follows the run in progress
    assert web.next_run({"ActiveState": "inactive"}, None, 1000) is None
    assert web.next_run({}, None, 1000) is None


def test_favicon(client):
    status, body = client.get("/favicon.svg")
    assert status == 200 and body.startswith("<svg")


def test_release_from_dashboard(client, populated):
    status, r = client.post("/release", {"name": EARLY, "mode": "trim", "trim": "4:30:00"})
    assert status == 200 and r["ok"], r
    rec = StateStore(populated.cfg.paths.state_file).get(EARLY)
    assert rec["stage"] == "seen" and rec["release"] == {"trim_seconds": 4.5 * 3600}
    hist = history(populated)
    try:
        ev = hist.events_for(EARLY)[0]
        assert ev["outcome"] == "released" and ev["run_id"] is None and "dashboard" in ev["detail"]
    finally:
        hist.close()


def test_release_no_trim(client, populated):
    status, r = client.post("/release", {"name": EARLY, "mode": "none"})
    assert status == 200 and r["ok"], r
    assert StateStore(populated.cfg.paths.state_file).get(EARLY)["release"] == {"trim_seconds": 0.0}


def test_release_bad_input_is_an_error_not_a_crash(client, populated):
    _, r = client.post("/release", {"name": EARLY, "mode": "trim", "trim": "soon"})
    assert not r["ok"] and "isn't a time" in r["err"]
    _, r = client.post("/release", {"name": SUNDAY, "mode": "none"})
    assert not r["ok"] and "not held" in r["err"]
    assert StateStore(populated.cfg.paths.state_file).get(EARLY)["stage"] == "held"


def test_cross_site_post_refused(client, populated):
    status, _ = client.post("/release", {"name": EARLY, "mode": "none"}, origin=False)
    assert status == 403
    assert StateStore(populated.cfg.paths.state_file).get(EARLY)["stage"] == "held"


def test_password_required_when_set(populated):
    c = Client(populated.cfg, password="s3cret")
    try:
        assert c.get("/")[0] == 401
        assert c.get("/", auth="wrong")[0] == 401
        assert c.get("/", auth="s3cret")[0] == 200
    finally:
        c.close()


def test_monday_recording_page(tmp_path):
    h = Harness(tmp_path)
    h.add(MONDAY)
    for _ in range(2):
        hist = History.for_config(h.cfg)
        run_once(h.cfg, h.deps, hist)
        hist.close()
    c = Client(h.cfg)
    try:
        status, body = c.get("/recording?" + urlencode({"name": MONDAY}, quote_via=quote))
        assert status == 200 and "no trim" in body
    finally:
        c.close()


# --- deploy status ----------------------------------------------------------


def write_deploy(h, **data):
    path = h.cfg.paths.state_file.with_name("deploy.json")
    path.write_text(json.dumps({"checked_at": 1_800_000_000, **data}))
    return path


def test_build_and_deploy_shown(populated, tmp_path, monkeypatch):
    build = tmp_path / "build.json"
    build.write_text(
        json.dumps({"commit": "a" * 40, "short": "aaaaaaa", "subject": "Fix the thing", "installed_at": 1})
    )
    monkeypatch.setattr(web, "BUILD_FILE", build)
    write_deploy(
        populated, status="waiting", message="CI hasn't finished for bbbbbbb", commit="a" * 40, target="b" * 40
    )
    populated.cfg.paths.state_file.with_name("deploy.log").write_text("=== installing\n<pip output>\n")
    c = Client(populated.cfg)
    try:
        _, body = c.get("/system")
        assert "aaaaaaa" in body and "Fix the thing" in body
        assert "CI hasn&#x27;t finished" in body and "Next up" in body
        assert "&lt;pip output&gt;" in body  # deploy log shown, escaped
        _, home = c.get("/")
        assert "/commit/" + "a" * 40 in home  # footer links the running commit
        assert "Deploy waiting" not in home  # not a problem, so no alert
    finally:
        c.close()


def test_failed_deploy_alerts_on_overview(client, populated):
    write_deploy(
        populated, status="rolled-back", message="abc failed to deploy; rolled back to def", failed_commit="c" * 40
    )
    _, body = client.get("/")
    assert "Deploy rolled-back" in body and "rolled back to def" in body
    _, body = client.get("/system")
    assert "Skipped (failed)" in body


def test_no_deploy_info_is_fine(client, monkeypatch, tmp_path):
    monkeypatch.setattr(web, "BUILD_FILE", tmp_path / "missing.json")
    status, body = client.get("/system")
    assert status == 200 and "id=deploy" not in body


def test_skipped_backlog_shown_and_releasable(tmp_path):
    h = Harness(tmp_path)
    h.now += 30 * 86400  # first install, a month after this recording
    h.add(SUNDAY)
    hist = History.for_config(h.cfg)
    run_once(h.cfg, h.deps, hist)
    hist.close()
    c = Client(h.cfg)
    try:
        _, body = c.get("/recordings?show=skipped")
        assert SUNDAY in body and "skipped" in body
        _, queue = c.get("/recordings")
        assert SUNDAY not in queue  # the backlog doesn't clutter the queue
        _, page = c.get("/recording?" + urlencode({"name": SUNDAY}, quote_via=quote))
        assert "Release" in page
        status, r = c.post("/release", {"name": SUNDAY, "mode": "none"})
        assert status == 200 and r["ok"], r
        assert StateStore(h.cfg.paths.state_file).get(SUNDAY)["stage"] == "seen"
    finally:
        c.close()


# --- uploading the files the uploader needs ----------------------------------


def upload(c, key, data: bytes, auth="s3cret", origin=True):
    req = urllib.request.Request(c.base + f"/upload/{key}", data=data, method="POST")
    req.add_header("Accept", "application/json")
    req.add_header("Content-Type", "application/octet-stream")
    req.add_header("Origin", c.base if origin else "https://evil.example")
    if auth:
        req.add_header("Authorization", "Basic " + base64.b64encode(f"x:{auth}".encode()).decode())
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as ex:
        return ex.code, ex.read().decode()


TOKEN = json.dumps({"refresh_token": "r", "client_id": "c", "client_secret": "s"}).encode()


@pytest.fixture
def pw_client(populated):
    c = Client(populated.cfg, password="s3cret")
    yield c
    c.close()


def test_upload_token_from_dashboard(pw_client, populated):
    status, r = upload(pw_client, "token", TOKEN)
    assert status == 200 and r["ok"], r
    assert "Saved token.json" in r["msg"]
    assert json.loads(populated.cfg.youtube.token.read_text())["refresh_token"] == "r"
    _, page = pw_client.get("/system", auth="s3cret")
    assert "action='/upload/token'" in page and "present" in page


def test_wrong_upload_is_reported_not_saved(pw_client, populated):
    status, r = upload(pw_client, "client_secrets", TOKEN)
    assert status == 200 and not r["ok"] and "looks like token.json" in r["err"]
    assert not populated.cfg.youtube.client_secrets.exists()


@pytest.mark.parametrize(
    ("kw", "code"),
    [({"auth": None}, 401), ({"auth": "wrong"}, 401), ({"origin": False}, 403)],
)
def test_upload_refused_without_login_or_from_another_site(pw_client, populated, kw, code):
    assert upload(pw_client, "token", TOKEN, **kw)[0] == code
    assert not populated.cfg.youtube.token.exists()


def test_upload_unknown_file_404(pw_client):
    assert upload(pw_client, "config", b"x")[0] == 404


def test_uploads_off_without_a_password(client, populated):
    status, body = upload(client, "token", TOKEN, auth=None)
    assert status == 403 and "WEB_PASSWORD" in body
    assert not populated.cfg.youtube.token.exists()
    _, page = client.get("/system")
    assert "Uploading here is off" in page and "action='/upload/" not in page


# --- processing one recording ------------------------------------------------


def put_files(cfg):
    for p in (cfg.youtube.client_secrets, cfg.youtube.token, cfg.paths.intro_clip):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")


def test_process_button(client, populated, monkeypatch):
    req = populated.cfg.paths.state_file.with_name("process.json")
    _, page = client.get("/recordings?show=all")
    # only the waiting one: not the uploaded, held or ignored ones
    assert page.count('action="/process"') == 1
    _, page = client.get("/recording?" + urlencode({"name": WAITING}, quote_via=quote))
    assert 'action="/process"' in page

    _, r = client.post("/process", {"name": WAITING})
    assert not r["ok"] and "intro.mp4" in r["err"] and not req.exists()

    put_files(populated.cfg)
    monkeypatch.setattr(web.App, "run_now", lambda self: ("", "no systemd"))
    _, r = client.post("/process", {"name": WAITING})
    assert r["err"] == "no systemd" and not req.exists()

    monkeypatch.setattr(web.App, "run_now", lambda self: ("started", ""))
    _, r = client.post("/process", {"name": WAITING})
    assert r["ok"] and json.loads(req.read_text())["name"] == WAITING
    _, r = client.post("/process", {"name": SUNDAY})
    assert "already on YouTube" in r["err"]


def test_correct_the_trim_and_reupload(client, populated, monkeypatch):
    h, cfg = populated, populated.cfg
    monkeypatch.setattr(pipeline.render_mod, "probe_duration", lambda p, ffprobe: 5400.0)
    monkeypatch.setattr(web.App, "run_now", lambda self: ("started", ""))
    put_files(cfg)
    page_url = "/recording?" + urlencode({"name": SUNDAY}, quote_via=quote)

    assert client.get("/recordings?show=all")[1].count("Fix trim") == 1
    page = client.get(page_url)[1]
    assert 'action="/reupload"' in page and 'value="18:17"' in page
    for name, trim, why in (
        (SUNDAY, "18:17", "already cut"),
        (SUNDAY, "1:30:00", "past the end"),
        (SUNDAY, "soon", "isn't a time"),
        (WAITING, "5:00", "hasn't finished uploading"),
        ("../x.mp4", "5:00", "hasn't finished uploading"),
    ):
        _, r = client.post("/reupload", {"name": name, "trim": trim})
        assert why in r["err"], r
    assert h.state(SUNDAY)["stage"] == "done"

    _, r = client.post("/reupload", {"name": SUNDAY, "trim": "15:30"})
    assert r["ok"], r
    assert not client.post("/reupload", {"name": SUNDAY, "trim": "16:00"})[1]["ok"]  # already under way
    assert "still on YouTube" not in client.get("/")[1]  # not until the new one is up
    assert "Re-upload: renders on the next run" in client.get(page_url)[1]

    assert h.run()[SUNDAY].status == "done"
    assert h.renders[-1].trim_seconds == 930.0 and len(h.uploader.calls) == 2
    rec = h.state(SUNDAY)
    assert rec["video_id"] == "vid2" and rec["trim_source"] == "manual"
    assert [v["video_id"] for v in rec["replaced"]] == ["vid1"]
    assert "2 of 10 uploads used today" in client.get("/recordings")[1]
    for path in ("/", page_url):
        page = client.get(path)[1]
        assert "still on YouTube" in page and "studio.youtube.com/video/vid1/edit" in page

    h.run()
    assert sum(j.source.name == SUNDAY for j in h.renders) == 2  # once only
    assert not client.post("/old-removed", {"name": SUNDAY, "video_id": "vid2"})[1]["ok"]
    assert client.post("/old-removed", {"name": SUNDAY, "video_id": "vid1"})[1]["ok"]
    assert "still on YouTube" not in client.get("/")[1]


def test_failed_reupload_keeps_the_new_trim(client, populated, monkeypatch):
    h = populated
    monkeypatch.setattr(pipeline.render_mod, "probe_duration", lambda p, ffprobe: 5400.0)
    monkeypatch.setattr(web.App, "run_now", lambda self: ("", "no systemd"))
    put_files(h.cfg)
    _, r = client.post("/reupload", {"name": SUNDAY, "trim": "0"})
    assert "queued for the next run" in r["err"]
    h.render_fails = 1
    assert h.run()[SUNDAY].error
    assert h.run()[SUNDAY].status == "done"
    assert [j.trim_seconds for j in h.renders if j.source.name == SUNDAY] == [1097.0, 0.0]


def test_queue_is_listed_oldest_first(tmp_path):
    h = Harness(tmp_path)
    names = ["2026-05-17 10-15-00.mp4", "2026-05-03 10-15-00.mp4", "2026-05-10 10-15-00.mp4"]
    for n in names:
        h.add(n)
    rows = web.recordings(h.cfg, StateStore(h.cfg.paths.state_file))
    assert [r["name"] for r in rows] == sorted(names)


# --- daily limit --------------------------------------------------------------


def test_daily_limit_from_dashboard(client, populated, monkeypatch):
    monkeypatch.setattr(web.App, "run_now", lambda self: ("started", ""))
    put_files(populated.cfg)
    _, page = client.get("/recordings")
    assert "1 of 10 uploads used today" in page
    _, r = client.post("/limit", {"limit": "1"})
    assert r["ok"] and "Up to 1" in r["msg"]
    _, page = client.get("/recordings")
    assert "1 of 1 uploads used today" in page and "Back to 10" in page
    _, r = client.post("/process", {"name": WAITING})
    assert "limit is used up" in r["err"]
    for bad in ("x", "-1", "101"):
        assert not client.post("/limit", {"limit": bad})[1]["ok"]
    assert client.post("/limit", {"limit": ""})[1]["ok"]
    assert "1 of 10 uploads used today" in client.get("/recordings")[1]
    assert client.post("/process", {"name": WAITING})[1]["ok"]


def test_queue_backlog_from_dashboard(tmp_path):
    h = Harness(tmp_path)
    h.now += 60 * 86400
    h.add(SUNDAY)
    h.run()
    c = Client(h.cfg)
    try:
        assert "Queue all 1" in c.get("/recordings?show=skipped")[1]
        assert "Queue all" not in c.get("/recordings?show=all")[1]
        assert c.post("/queue-skipped", {})[1]["ok"]
        assert h.state(SUNDAY)["stage"] == "seen"
        c.post("/limit", {"limit": "0"})
        assert "continues after midnight" in c.get("/recordings")[1]
    finally:
        c.close()


def test_queue_one_skipped_from_dashboard(tmp_path):
    h = Harness(tmp_path)
    h.now += 60 * 86400
    h.add(SUNDAY)
    h.add(MONDAY)
    h.run()
    c = Client(h.cfg)
    try:
        assert c.get("/recordings?show=skipped")[1].count('action="/queue"') == 2
        assert 'action="/queue"' in c.get("/recording?" + urlencode({"name": SUNDAY}, quote_via=quote))[1]
        assert not c.post("/queue", {})[1]["ok"]  # a missing name must not queue everything
        assert h.state(SUNDAY)["stage"] == "skipped"
        assert c.post("/queue", {"name": SUNDAY})[1]["ok"]
        assert h.state(SUNDAY)["stage"] == "seen" and h.state(MONDAY)["stage"] == "skipped"
        assert not c.post("/queue", {"name": SUNDAY})[1]["ok"]
        assert c.get("/recordings?show=all")[1].count('action="/queue"') == 1
    finally:
        c.close()
    assert h.run()[SUNDAY].status == "done"


def test_logs_update_themselves(client, populated):
    for path in ("/logs", "/logs?level=warning"):
        assert "<div id=live data-live>" in client.get(path)[1]
    assert "<div id=live>" in client.get("/runs/2")[1]  # finished: nothing more to come
    hist = history(populated)
    try:
        hist.begin_run(365)
        hist.log(1.0, "INFO", "halfway there")
        # visible to the dashboard while the run is still going
        _, page = client.get("/runs/4")
        assert "<div id=live data-live>" in page and "halfway there" in page
        assert "halfway there" in client.get("/logs")[1]
    finally:
        hist.close()


def test_unclear_upload_is_settled_from_the_dashboard(client, populated):
    store = StateStore(populated.cfg.paths.state_file)
    store.update(EARLY, unclear=True, reason="It may already be on YouTube")
    page = client.get("/")[1]
    assert 'action="/settle-upload"' in page and 'action="/release"' not in page
    _, r = client.post("/settle-upload", {"name": EARLY, "video": "nonsense"})
    assert not r["ok"] and "link" in r["err"]
    _, r = client.post("/settle-upload", {"name": EARLY, "video": "https://youtu.be/abcdefghijk"})
    assert r["ok"], r
    assert StateStore(populated.cfg.paths.state_file).get(EARLY)["stage"] == "uploaded"


def test_system_shows_the_render_disk_and_the_share(client, populated, monkeypatch):
    asked = []
    usage = type("Usage", (), {"free": 5, "used": 95, "total": 100})()
    monkeypatch.setattr(web, "disk_usage", lambda p: asked.append(p) or usage)
    page = client.get("/system")[1]
    assert "Render disk" in page and "Recordings share" in page
    assert asked == [populated.cfg.paths.work_dir, populated.cfg.paths.watch_dir]
