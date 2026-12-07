"""YouTube upload against a stub client. No network, no credentials."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from service_upload import upload
from service_upload.upload import UploadError, YouTubeUploader, make_title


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


def test_upload_is_unlisted_never_public():
    svc, up = make([(None, {"id": "abc"})])
    assert up.upload(Path("x.mp4"), **ARGS) == "abc"
    body = svc.inserts[0]["body"]
    assert body["status"]["privacyStatus"] == "unlisted"
    assert upload.PRIVACY_STATUS == "unlisted"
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
