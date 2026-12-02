"""YouTube upload.

Uploads are **unlisted** on purpose, and the privacy status is not
configurable. YouTube locks uploads from unverified API projects to private
with no appeal, so a human publishes each video manually in Studio.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Protocol

log = logging.getLogger(__name__)

PRIVACY_STATUS = "unlisted"  # deliberate; do not change to "public"
SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
CHUNK_BYTES = 16 * 1024 * 1024
MAX_RETRIES = 6
RETRYABLE_STATUS = {500, 502, 503, 504}


class UploadError(RuntimeError):
    pass


class Uploader(Protocol):
    def upload(self, path: Path, *, title: str, description: str, tags: tuple[str, ...], category_id: str) -> str:
        """Upload ``path`` and return the YouTube video id."""


def make_title(template: str, recorded_at: datetime) -> str:
    """Fill the title template. Fields: ``{date}`` (datetime, so
    ``{date:%Y-%m-%d}`` works), ``{long_date}`` ("May 3, 2026") and
    ``{iso_date}`` ("2026-05-03")."""
    long_date = f"{recorded_at:%B} {recorded_at.day}, {recorded_at:%Y}"
    return template.format(date=recorded_at, long_date=long_date, iso_date=f"{recorded_at:%Y-%m-%d}")


def build_body(*, title: str, description: str, tags: tuple[str, ...], category_id: str) -> dict:
    return {
        "snippet": {
            "title": title[:100],
            "description": description,
            "tags": list(tags),
            "categoryId": category_id,
        },
        "status": {
            "privacyStatus": PRIVACY_STATUS,
            "selfDeclaredMadeForKids": False,
        },
    }


def _retryable(exc: Exception) -> bool:
    status = getattr(getattr(exc, "resp", None), "status", None)
    if status is not None:
        return int(status) in RETRYABLE_STATUS
    return isinstance(exc, (OSError, TimeoutError))


class YouTubeUploader:
    """Resumable upload through a googleapiclient ``youtube`` v3 resource."""

    def __init__(self, service, media_factory: Callable[[Path], object] | None = None, sleep=time.sleep):
        self._service = service
        self._media_factory = media_factory or self._default_media
        self._sleep = sleep

    @staticmethod
    def _default_media(path: Path):
        from googleapiclient.http import MediaFileUpload

        return MediaFileUpload(str(path), mimetype="video/mp4", chunksize=CHUNK_BYTES, resumable=True)

    @classmethod
    def from_files(cls, client_secrets: Path, token: Path) -> "YouTubeUploader":
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        if not token.exists():
            raise UploadError(f"no OAuth token at {token}; run service-upload-authorize on a desktop first")
        creds = Credentials.from_authorized_user_file(str(token), SCOPES)
        if not creds.valid:
            if creds.expired and creds.refresh_token:
                creds.refresh(Request())
                tmp = token.with_name(token.name + ".tmp")
                tmp.write_text(creds.to_json(), encoding="utf-8")
                tmp.replace(token)
            else:
                raise UploadError(f"OAuth token at {token} is invalid; re-run service-upload-authorize")
        return cls(build("youtube", "v3", credentials=creds, cache_discovery=False))

    def upload(self, path: Path, *, title: str, description: str, tags: tuple[str, ...], category_id: str) -> str:
        body = build_body(title=title, description=description, tags=tags, category_id=category_id)
        request = self._service.videos().insert(part="snippet,status", body=body, media_body=self._media_factory(path))
        response = None
        retries = 0
        while response is None:
            try:
                status, response = request.next_chunk()
                retries = 0
                if status is not None:
                    log.info("upload %s: %d%%", path.name, int(status.progress() * 100))
            except Exception as exc:  # noqa: BLE001 - classify below
                if not _retryable(exc) or retries >= MAX_RETRIES:
                    raise UploadError(f"upload of {path.name} failed: {exc}") from exc
                retries += 1
                delay = min(2**retries, 64)
                log.warning("upload %s: retryable error (%s), retry %d in %ds", path.name, exc, retries, delay)
                self._sleep(delay)
        video_id = response.get("id") if isinstance(response, dict) else None
        if not video_id:
            raise UploadError(f"upload of {path.name} returned no video id: {response!r}")
        return video_id
