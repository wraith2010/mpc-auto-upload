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
