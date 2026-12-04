"""Run history for the dashboard: every run, what happened to each recording, and its log.

SQLite in WAL mode next to ``state.json``, so the dashboard can read while a run
writes. ``state.json`` stays the source of truth for where each recording is;
this is the record of how it got there. Old runs are pruned after
``dashboard.history_days``; quiet runs (nothing new, nothing done) after a week.
"""

from __future__ import annotations

import json
import logging
import socket
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .config import Config

QUIET_KEEP_DAYS = 7

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    started REAL NOT NULL,
    finished REAL,
    quiet INTEGER NOT NULL DEFAULT 1,   -- 1 = nothing new, rendered, uploaded, held or failed
    stats TEXT,                          -- JSON {outcome: count}
    errors TEXT,                         -- JSON list of error messages
    host TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    run_id INTEGER,                      -- NULL for actions taken outside a run (release)
    ts REAL NOT NULL,
    name TEXT NOT NULL,                  -- recording filename
    outcome TEXT NOT NULL,               -- new | held | rendered | uploaded | done | error | released
    detail TEXT,
    data TEXT                            -- JSON extras (trim, detection, video id, ...)
);
CREATE INDEX IF NOT EXISTS events_run ON events(run_id);
CREATE INDEX IF NOT EXISTS events_name ON events(name);
CREATE TABLE IF NOT EXISTS log (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL,
    ts REAL NOT NULL,
    level TEXT NOT NULL,
    msg TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS log_run ON log(run_id);
"""


def history_path(cfg: Config) -> Path:
    return cfg.paths.state_file.with_name("history.db")


class History:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        # The log handler may be called from another thread (HTTP client internals).
        self.db = sqlite3.connect(path, timeout=30, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.db.commit()
        self.run_id: int | None = None
        self._lock = threading.Lock()

    @classmethod
    def for_config(cls, cfg: Config) -> History:
        return cls(history_path(cfg))

    # ----------------------------------------------------------------- write
    def _write(self, sql: str, args: tuple) -> int | None:
        with self._lock:
            cur = self.db.execute(sql, args)
            self.db.commit()
            return cur.lastrowid

    def begin_run(self, keep_days: int) -> int:
        self.prune(keep_days)
        self.run_id = self._write("INSERT INTO runs(started, host) VALUES(?, ?)", (time.time(), socket.gethostname()))
        return self.run_id

    def end_run(self, stats: dict[str, int], errors: list[str]) -> None:
        if self.run_id is None:
            return
        quiet = int(not any(stats.values()) and not errors)
        self._write(
            "UPDATE runs SET finished=?, quiet=?, stats=?, errors=? WHERE id=?",
            (time.time(), quiet, json.dumps(stats), json.dumps(errors), self.run_id),
        )

    def event(self, name: str, outcome: str, detail: str = "", data: dict[str, Any] | None = None) -> None:
        self._write(
            "INSERT INTO events(run_id, ts, name, outcome, detail, data) VALUES(?,?,?,?,?,?)",
            (self.run_id, time.time(), name, outcome, detail, json.dumps(data) if data else None),
        )

    def log(self, ts: float, level: str, msg: str) -> None:
        if self.run_id is not None:
            self._write("INSERT INTO log(run_id, ts, level, msg) VALUES(?,?,?,?)", (self.run_id, ts, level, msg))

    def prune(self, keep_days: int) -> None:
        now = time.time()
        old = "SELECT id FROM runs WHERE started < ? OR (quiet = 1 AND finished IS NOT NULL AND started < ?)"
        args = (now - keep_days * 86400, now - QUIET_KEEP_DAYS * 86400)
        with self._lock:
            self.db.execute(f"DELETE FROM log WHERE run_id IN ({old})", args)
            self.db.execute(f"DELETE FROM events WHERE run_id IN ({old})", args)
            self.db.execute("DELETE FROM events WHERE run_id IS NULL AND ts < ?", (args[0],))
            self.db.execute(
                "DELETE FROM runs WHERE started < ? OR (quiet = 1 AND finished IS NOT NULL AND started < ?)", args
            )
            self.db.commit()

    # ------------------------------------------------------------------ read
    @staticmethod
    def _run(row: sqlite3.Row) -> dict:
        r = dict(row)
        r["stats"] = json.loads(r["stats"]) if r["stats"] else {}
        r["errors"] = json.loads(r["errors"]) if r["errors"] else []
        return r

    @staticmethod
    def _event(row: sqlite3.Row) -> dict:
        e = dict(row)
        e["data"] = json.loads(e["data"]) if e["data"] else {}
        return e

    def runs(self, limit: int = 50, before: int | None = None, include_quiet: bool = False) -> list[dict]:
        sql, args = "SELECT * FROM runs WHERE 1=1", []
        if before is not None:
            sql += " AND id < ?"
            args.append(before)
        if not include_quiet:  # always show an unfinished run: it may be running or have died
            sql += " AND (quiet = 0 OR finished IS NULL)"
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        return [self._run(r) for r in self.db.execute(sql, args)]

    def last_run(self) -> dict | None:
        row = self.db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        return self._run(row) if row else None

    def run(self, run_id: int) -> dict | None:
        row = self.db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        return self._run(row) if row else None

    def events(self, run_id: int) -> list[dict]:
        return [self._event(r) for r in self.db.execute("SELECT * FROM events WHERE run_id=? ORDER BY id", (run_id,))]

    def events_for(self, name: str) -> list[dict]:
        return [self._event(r) for r in self.db.execute("SELECT * FROM events WHERE name=? ORDER BY id DESC", (name,))]

    def logs(self, run_id: int) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM log WHERE run_id=? ORDER BY id", (run_id,))]

    def recent_logs(self, limit: int = 500, min_level: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM log", []
        if min_level == "WARNING":
            sql += " WHERE level IN ('WARNING', 'ERROR', 'CRITICAL')"
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in self.db.execute(sql, args)][::-1]

    def recent_events(self, limit: int = 50) -> list[dict]:
        return [self._event(r) for r in self.db.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))]

    def totals(self, days: int = 7) -> dict[str, int]:
        """Run stats summed over the last ``days`` days, plus 'runs'."""
        out: dict[str, int] = {"runs": 0}
        for (stats,) in self.db.execute(
            "SELECT stats FROM runs WHERE started > ? AND stats IS NOT NULL", (time.time() - days * 86400,)
        ):
            out["runs"] += 1
            for k, v in json.loads(stats).items():
                out[k] = out.get(k, 0) + int(v)
        return out

    def recent_errors(self, days: int = 7) -> list[dict]:
        """Error messages from recent runs, newest first: [{run_id, ts, msg}]."""
        out = []
        for r in self.db.execute(
            "SELECT id, started, errors FROM runs WHERE started > ? AND errors NOT IN ('[]', '') ORDER BY id DESC",
            (time.time() - days * 86400,),
        ):
            for msg in json.loads(r["errors"] or "[]"):
                out.append({"run_id": r["id"], "ts": r["started"], "msg": msg})
        return out

    def close(self) -> None:
        self.db.close()


class HistoryLogHandler(logging.Handler):
    """Copies a run's log lines into the history: ours at INFO and up, anyone's at WARNING and up."""

    def __init__(self, history: History):
        super().__init__(logging.INFO)
        self.history = history
        self.setFormatter(logging.Formatter("%(message)s"))

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno >= logging.WARNING or record.name.startswith("service_upload")

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.history.log(record.created, record.levelname, self.format(record))
        except Exception:
            self.handleError(record)
