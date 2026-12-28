"""Persistent per-recording state, keyed by filename.

Each recording moves through stages::

    seen ──► rendered ──► uploaded ──► done
      │
      └──► held   (needs a human; see ``service-upload release``)

* ``seen``: we've observed the file. Size and timestamps let the watcher
  decide when it's finished being written.
* ``rendered``: the output exists in the work dir. A crash during upload
  re-enters here and uploads again **without** re-rendering.
* ``uploaded``: YouTube accepted it and we have a video id. It is never
  uploaded again, even if cleanup crashes before ``done``.
* ``done``: the render is deleted. The original stays in the watch folder.

While an upload is under way the record has ``upload_session``, so a retry carries
on with it. ``unclear`` marks a held recording that may or may not have reached
YouTube: it goes nowhere until a person says (``service-upload settle``).

Writes go to a temp file followed by an atomic rename, so a crash can't leave
half-written JSON.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any

STATE_VERSION = 1


class Stage(str, Enum):
    SEEN = "seen"
    RENDERED = "rendered"
    UPLOADED = "uploaded"
    DONE = "done"
    HELD = "held"
    SKIPPED = "skipped"  # already old when first seen: never processed unless released


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class StateStore:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self._records: dict[str, dict[str, Any]] = {}
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            self._records = {}
            return
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self._records = dict(data.get("recordings", {}))

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        payload = {"version": STATE_VERSION, "recordings": self._records}
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)

    def get(self, name: str) -> dict[str, Any] | None:
        rec = self._records.get(name)
        return dict(rec) if rec is not None else None

    def stage(self, name: str) -> Stage | None:
        rec = self._records.get(name)
        return Stage(rec["stage"]) if rec else None

    def update(self, name: str, **fields: Any) -> dict[str, Any]:
        """Merge ``fields`` into the record, stamp it, and save immediately."""
        rec = self._records.setdefault(name, {"first_seen": utc_now_iso()})
        for k, v in fields.items():
            rec[k] = v.value if isinstance(v, Enum) else v
        rec["updated"] = utc_now_iso()
        self.save()
        return dict(rec)

    def items(self):
        return sorted((k, dict(v)) for k, v in self._records.items())
