"""Replacing client_secrets.json, token.json and intro.mp4 from the dashboard."""

from __future__ import annotations

import io
import json
import os
import sys

import pytest

from service_upload import files
from service_upload.render import RenderError
from tests.test_pipeline import Harness

SECRETS = {"installed": {"client_id": "1234-abc.apps.googleusercontent.com", "client_secret": "x"}}
TOKEN = {"token": "t", "refresh_token": "r", "client_id": "1234-abc", "client_secret": "x"}


@pytest.fixture
def cfg(tmp_path):
    h = Harness(tmp_path)
    h.cfg.paths.intro_clip.parent.mkdir(parents=True, exist_ok=True)
    return h.cfg


def save(cfg, key, data: bytes, length=None, probe=None):
    return files.save_upload(cfg, key, io.BytesIO(data), len(data) if length is None else length, probe)


def leftovers(path):
    return [p.name for p in path.parent.iterdir() if p.name.endswith(".upload")]


def test_client_secrets_saved_privately(cfg):
    summary = save(cfg, "client_secrets", json.dumps(SECRETS).encode())
    dest = cfg.youtube.client_secrets
    assert json.loads(dest.read_text()) == SECRETS and "1234" in summary
    if sys.platform != "win32":
        assert dest.stat().st_mode & 0o777 == 0o600
    assert leftovers(dest) == []


def test_replacing_keeps_the_previous_file(cfg):
    save(cfg, "token", json.dumps(TOKEN).encode())
    newer = {**TOKEN, "refresh_token": "r2"}
    save(cfg, "token", json.dumps(newer).encode())
    assert json.loads(cfg.youtube.token.read_text())["refresh_token"] == "r2"
    assert json.loads(cfg.youtube.token.with_name("token.json.prev").read_text())["refresh_token"] == "r"


@pytest.mark.parametrize(
    ("key", "data", "err"),
    [
        ("client_secrets", json.dumps(TOKEN).encode(), "looks like token.json"),
        ("token", json.dumps(SECRETS).encode(), "looks like client_secrets.json"),
        ("token", json.dumps({"token": "t"}).encode(), "no refresh_token"),
        ("token", b"\x00\x01not json", "isn't a JSON file"),
        ("client_secrets", b"[1, 2]", "right kind"),
    ],
)
def test_wrong_file_is_refused_and_nothing_replaced(cfg, key, data, err):
    dest = files.NEEDED[key].path(cfg)
    dest.write_text("good")
    with pytest.raises(files.UploadError, match=err):
        save(cfg, key, data)
    assert dest.read_text() == "good" and leftovers(dest) == []


def test_cut_off_upload_is_refused(cfg):
    with pytest.raises(files.UploadError, match="cut off"):
        save(cfg, "token", json.dumps(TOKEN).encode(), length=10_000)
    assert not cfg.youtube.token.exists() and leftovers(cfg.youtube.token) == []


def test_size_limits(cfg):
    with pytest.raises(files.UploadError, match="empty or too large"):
        save(cfg, "token", b"")
    with pytest.raises(files.UploadError, match="empty or too large"):
        save(cfg, "token", b"{}", length=files.NEEDED["token"].max_bytes + 1)


def test_intro_checked_with_ffprobe(cfg):
    seen = []

    def probe(path, ffprobe):
        seen.append((path.name, ffprobe))
        return 12.0

    assert save(cfg, "intro", b"fake mp4", probe=probe) == "12.0s long"
    assert seen == [(".intro.mp4.upload", cfg.tools.ffprobe)]
    assert cfg.paths.intro_clip.read_bytes() == b"fake mp4"
    if sys.platform != "win32":
        assert cfg.paths.intro_clip.stat().st_mode & 0o777 == 0o644


def test_intro_that_isnt_a_video_or_is_too_long(cfg):
    def unreadable(path, ffprobe):
        raise RenderError("Invalid data found")

    with pytest.raises(files.UploadError, match="couldn't read"):
        save(cfg, "intro", b"text", probe=unreadable)
    with pytest.raises(files.UploadError, match="under 10 minutes"):
        save(cfg, "intro", b"long", probe=lambda p, f: 3600.0)
    assert not cfg.paths.intro_clip.exists()


def test_status(cfg):
    save(cfg, "token", json.dumps(TOKEN).encode())
    rows = {r["key"]: r for r in files.status(cfg)}
    assert rows["token"]["present"] and rows["token"]["size"] > 0
    assert not rows["client_secrets"]["present"] and not rows["intro"]["present"]


def test_missing_folder_is_a_clear_error(cfg):
    os.rmdir(cfg.paths.intro_clip.parent)
    with pytest.raises(files.UploadError, match="doesn't exist"):
        save(cfg, "intro", b"x", probe=lambda p, f: 5.0)
