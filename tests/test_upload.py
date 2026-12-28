"""YouTube upload against a stub client. No network, no credentials."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from service_upload import upload
from service_upload.upload import UploadError, YouTubeUploader, make_description, make_title


class HttpLikeError(Exception):
    def __init__(self, status):
        super().__init__(f"HTTP {status}")
        self.resp = type("Resp", (), {"status": status})()


class FakeRequest:
    def __init__(self, script):
        self.script = list(script)

    def next_chunk(self):
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


class FakeService:
    def __init__(self, script):
        self.script = script
        self.inserts = []

    def videos(self):
        return self

    def insert(self, **kwargs):
        self.inserts.append(kwargs)
        return FakeRequest(self.script)


def make(script):
    svc = FakeService(script)
    return svc, YouTubeUploader(svc, media_factory=lambda p: ("media", p), sleep=lambda s: None)


ARGS = dict(title="T", description="D", tags=("a",), category_id="29")


def test_upload_is_public():
    svc, up = make([(None, {"id": "abc"})])
    assert up.upload(Path("x.mp4"), **ARGS) == "abc"
    body = svc.inserts[0]["body"]
    assert body["status"]["privacyStatus"] == "public"
    assert body["snippet"]["title"] == "T"
    assert body["snippet"]["categoryId"] == "29"


def test_retries_transient_errors():
    _svc, up = make([HttpLikeError(503), OSError("reset"), (None, {"id": "abc"})])
    assert up.upload(Path("x.mp4"), **ARGS) == "abc"


def test_does_not_retry_client_errors():
    _svc, up = make([HttpLikeError(403)])
    with pytest.raises(UploadError):
        up.upload(Path("x.mp4"), **ARGS)


def test_gives_up_after_max_retries():
    _svc, up = make([HttpLikeError(500)] * (upload.MAX_RETRIES + 1))
    with pytest.raises(UploadError):
        up.upload(Path("x.mp4"), **ARGS)


def test_missing_video_id_is_an_error():
    _svc, up = make([(None, {})])
    with pytest.raises(UploadError):
        up.upload(Path("x.mp4"), **ARGS)


def test_title_is_truncated_to_youtube_limit():
    svc, up = make([(None, {"id": "abc"})])
    up.upload(Path("x.mp4"), **{**ARGS, "title": "x" * 150})
    assert len(svc.inserts[0]["body"]["snippet"]["title"]) == 100


def test_title_names_the_day_it_was_recorded():
    template = "Sunday Service – {long_date}"
    assert make_title(template, datetime(2026, 12, 23)) == "Wednesday Service – December 23, 2026"
    assert make_title(template, datetime(2026, 12, 6)) == "Sunday Service – December 6, 2026"


@pytest.mark.parametrize(
    ("at", "name"),
    [
        (datetime(2026, 12, 24, 19), "Christmas Eve"),
        (datetime(2026, 12, 25, 10), "Christmas Day"),
        (datetime(2028, 12, 24, 10, 15), "Sunday"),  # Christmas Eve on a Sunday: the morning service
        (datetime(2028, 12, 24, 19), "Christmas Eve"),
        (datetime(2026, 2, 18, 19), "Ash Wednesday"),
        (datetime(2026, 3, 29, 10), "Palm Sunday"),
        (datetime(2026, 4, 2, 19), "Maundy Thursday"),
        (datetime(2026, 4, 3, 19), "Good Friday"),
        (datetime(2026, 4, 5, 10), "Easter Sunday"),
        (datetime(2024, 3, 31, 10), "Easter Sunday"),
        (datetime(2025, 4, 20, 10), "Easter Sunday"),
        (datetime(2027, 3, 28, 10), "Easter Sunday"),
        (datetime(2038, 4, 25, 10), "Easter Sunday"),
    ],
)
def test_title_names_the_holiday(at, name):
    assert make_title("Sunday Service", at) == f"{name} Service"


def test_default_description_matches_the_hand_written_one():
    from service_upload.config import Schedule

    assert make_description("", datetime(2026, 5, 17, 10, 15), Schedule()) == (
        "Join us for Sunday worship at Marple Presbyterian Church — a place where all are welcome. "
        "Watch live every Sunday at 10:30 AM on Twitch, or catch up anytime right here on YouTube.\n"
        "Live on Twitch: https://www.twitch.tv/marplepresbyteriandigital\n"
        "Visit us online: https://www.marplepres.org/\n"
        "Recorded: May 17, 2026"
    )
    wednesday = make_description("", datetime(2026, 12, 23, 19, 0), Schedule())
    assert wednesday.startswith("Join us at Marple") and wednesday.endswith("December 23, 2026")
    eve = make_description("", datetime(2026, 12, 24, 19, 0), Schedule())
    assert eve.startswith("Join us for Christmas Eve worship at Marple") and "live every Sunday" in eve


def test_custom_description():
    from service_upload.config import Schedule

    d = datetime(2026, 5, 17)
    assert make_description("{weekday} {long_date}", d, Schedule()) == "Sunday May 17, 2026"
    assert make_description("odd {thing}", d, Schedule()) == "odd {thing}"  # doesn't block the upload


def test_make_title_fields():
    d = datetime(2026, 5, 3, 10, 15, 2)
    assert make_title("Service – {long_date}", d) == "Service – May 3, 2026"
    assert make_title("{iso_date} worship", d) == "2026-05-03 worship"
    assert make_title("{date:%d/%m/%Y}", d) == "03/05/2026"


def test_from_files_requires_token(tmp_path):
    with pytest.raises(UploadError, match="authorize"):
        YouTubeUploader.from_files(tmp_path / "cs.json", tmp_path / "token.json")


def test_authorize_asks_which_account(tmp_path, monkeypatch):
    from google_auth_oauthlib import flow as flow_mod

    from service_upload import authorize

    seen = {}

    class Creds:
        refresh_token = "r"

        def to_json(self):
            return '{"refresh_token": "r"}'

    class Flow:
        @classmethod
        def from_client_secrets_file(cls, path, scopes):
            return cls()

        def run_local_server(self, **kw):
            seen.update(kw)
            return Creds()

    monkeypatch.setattr(flow_mod, "InstalledAppFlow", Flow)
    secrets = tmp_path / "cs.json"
    secrets.write_text("{}")
    token = tmp_path / "token.json"
    assert authorize.main(["--client-secrets", str(secrets), "--token", str(token), "--no-browser"]) == 0
    assert token.read_text() == '{"refresh_token": "r"}'
    assert "select_account" in seen["prompt"].split() and "consent" in seen["prompt"].split()
    assert seen["open_browser"] is False and "{url}" in seen["authorization_prompt_message"]


# --- interrupted uploads, against Google's real client with a stub network -----


class FakeYouTube:
    """The resumable-upload side of YouTube, behind an httplib2-like ``http``."""

    def __init__(self):
        self.started, self.received, self.published = 0, 0, []
        self.lose_reply = self.forgotten = self.down = False

    def request(self, uri, method="GET", body=None, headers=None, **_):
        import httplib2

        if self.down:
            raise httplib2.ServerNotFoundError("no DNS")
        headers = {k.lower(): v for k, v in (headers or {}).items()}
        if method == "POST":
            self.started, self.received = self.started + 1, 0
            return httplib2.Response({"status": 200, "location": f"https://up/{self.started}"}), b""
        if self.forgotten:
            return httplib2.Response({"status": 404}), b"gone"
        sent, _, total = headers["content-range"].removeprefix("bytes ").partition("/")
        if sent != "*":
            self.received = int(sent.split("-")[1]) + 1
            if self.received == int(total):
                self.published.append(f"vid{self.started}")
                if self.lose_reply:
                    self.down = True
                    raise ConnectionResetError("lost the reply")
        if self.received == int(total):
            return httplib2.Response({"status": 200}), b'{"id": "%s"}' % self.published[-1].encode()
        return httplib2.Response({"status": 308, "range": f"bytes=0-{self.received - 1}"}), b""


@pytest.fixture
def tube(tmp_path):
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload

    video = tmp_path / "x.mp4"
    video.write_bytes(b"v" * 700_000)
    net = FakeYouTube()

    def uploader():
        return YouTubeUploader(
            build("youtube", "v3", http=net, cache_discovery=False, static_discovery=True),
            media_factory=lambda p: MediaFileUpload(str(p), "video/mp4", chunksize=256 * 1024, resumable=True),
            sleep=lambda s: None,
        )

    return net, uploader, video


def test_a_lost_reply_is_not_published_twice(tube):
    net, uploader, video = tube
    net.lose_reply, sessions = True, []
    with pytest.raises(upload.UploadOffline):
        uploader().upload(video, **ARGS, on_session=sessions.append)
    assert net.published == ["vid1"] and sessions == ["https://up/1"]
    net.down = False
    # a new process, later: it asks about the first upload rather than starting another
    assert uploader().upload(video, **ARGS, session=sessions[-1]) == "vid1"
    assert net.published == ["vid1"] and net.started == 1


def test_an_interrupted_upload_carries_on_where_it_stopped(tube):
    net, uploader, video = tube
    net.started, net.received = 1, 262_144
    assert uploader().upload(video, **ARGS, session="https://up/1") == "vid1"
    assert net.started == 1


def test_an_upload_youtube_has_forgotten_needs_a_person(tube):
    net, uploader, video = tube
    net.forgotten = True
    with pytest.raises(upload.UploadUnclear):
        uploader().upload(video, **ARGS, session="https://up/1")
    assert net.started == 0 and net.published == []


def test_no_network_counts_as_offline(tube):
    net, uploader, video = tube
    net.down = True
    with pytest.raises(upload.UploadOffline):
        uploader().upload(video, **ARGS)


def test_only_passing_sign_in_faults_count_as_offline():
    from google.auth.exceptions import RefreshError, TransportError

    assert upload._retryable(TransportError("no route"))
    assert not upload._retryable(RefreshError("invalid_grant"))
