"""YouTube upload.

Uploads are **public**, and the privacy status is not configurable. The API
project has passed YouTube's audit, so videos go live as soon as they upload.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Protocol

from .config import Schedule

log = logging.getLogger(__name__)

PRIVACY_STATUS = "public"
SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
CHUNK_BYTES = 16 * 1024 * 1024
MAX_RETRIES = 6
RETRYABLE_STATUS = {500, 502, 503, 504}


class UploadError(RuntimeError):
    pass


class Uploader(Protocol):
    def upload(self, path: Path, *, title: str, description: str, tags: tuple[str, ...], category_id: str) -> str:
        """Upload ``path`` and return the YouTube video id."""


DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def easter(year: int) -> date:
    """Western Easter Sunday (the anonymous Gregorian algorithm)."""
    a, (b, c) = year % 19, divmod(year, 100)
    d, e = divmod(b, 4)
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    n = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * n) // 451
    month, day = divmod(h + n - 7 * m + 114, 31)
    return date(year, month, day + 1)


def holiday(at: datetime) -> str | None:
    """The special service held at ``at``, such as "Christmas Eve", or None."""
    if (at.month, at.day) == (12, 24):
        # When it's also a Sunday, the morning is the ordinary service.
        return None if at.weekday() == 6 and at.hour < 14 else "Christmas Eve"
    if (at.month, at.day) == (12, 25):
        return "Christmas Day"
    return {
        timedelta(-46): "Ash Wednesday",
        timedelta(-7): "Palm Sunday",
        timedelta(-3): "Maundy Thursday",
        timedelta(-2): "Good Friday",
        timedelta(0): "Easter Sunday",
    }.get(at.date() - easter(at.year))


def make_title(template: str, recorded_at: datetime, service_weekday: int = 6) -> str:
    """Fill the title template. Fields: ``{date}`` (datetime, so
    ``{date:%Y-%m-%d}`` works), ``{long_date}`` ("May 3, 2026") and
    ``{iso_date}`` ("2026-05-03"). The service day's name in the template becomes
    the holiday or day of the recording: "Christmas Eve Service", "Thursday Service"."""
    template = template.replace(DAYS[service_weekday], holiday(recorded_at) or DAYS[recorded_at.weekday()])
    long_date = f"{recorded_at:%B} {recorded_at.day}, {recorded_at:%Y}"
    return template.format(date=recorded_at, long_date=long_date, iso_date=f"{recorded_at:%Y-%m-%d}")


SERVICE_INTRO = "Join us for {occasion} worship at Marple Presbyterian Church — a place where all are welcome."
OTHER_INTRO = "Join us at Marple Presbyterian Church — a place where all are welcome."  # recorded on another day
DEFAULT_DESCRIPTION = """\
{intro} Watch live every {weekday} at {service_time} on Twitch, or catch up anytime right here on YouTube.
Live on Twitch: https://www.twitch.tv/marplepresbyteriandigital
Visit us online: https://www.marplepres.org/
Recorded: {long_date}"""


def make_description(template: str, recorded_at: datetime, schedule: Schedule) -> str:
    """Fill the description template; a blank one means :data:`DEFAULT_DESCRIPTION`.

    Fields: those of :func:`make_title`, plus ``{intro}``, ``{weekday}`` and
    ``{service_time}`` (the regular service: "Sunday", "10:30 AM")."""
    weekday, at = DAYS[schedule.service_weekday], schedule.service_time
    occasion = holiday(recorded_at) or (weekday if recorded_at.weekday() == schedule.service_weekday else None)
    intro = SERVICE_INTRO.format(occasion=occasion) if occasion else OTHER_INTRO
    try:
        return (template.strip() or DEFAULT_DESCRIPTION).format(
            intro=intro,
            weekday=weekday,
            service_time=f"{at.hour % 12 or 12}:{at:%M} {'AM' if at.hour < 12 else 'PM'}",
            date=recorded_at,
            long_date=f"{recorded_at:%B} {recorded_at.day}, {recorded_at:%Y}",
            iso_date=f"{recorded_at:%Y-%m-%d}",
        )
    except (KeyError, IndexError, ValueError, AttributeError) as exc:
        # Not worth failing an upload over: use the text as written.
        log.warning("youtube.description has a bad {field} (%s); using it as written", exc)
        return template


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
    def from_files(cls, client_secrets: Path, token: Path) -> YouTubeUploader:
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
            except Exception as exc:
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
