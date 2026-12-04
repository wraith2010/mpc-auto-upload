#!/usr/bin/env python3
"""Did CI pass for a commit? Prints one word: success, pending or failure.

Used by auto-deploy.sh on the container, so it's standard library only. Reads
the GitHub checks API; the repo is public, so no token is needed (set
GITHUB_TOKEN if it ever goes private). Only check runs whose name starts with
the given prefix count, so the Pages workflow can't hold up or wave through a
deploy.

    python3 ci_status.py OWNER/REPO SHA [PREFIX]
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request

API = "https://api.github.com"


def fetch_check_runs(repo: str, sha: str, token: str | None = None) -> list[dict]:
    req = urllib.request.Request(
        f"{API}/repos/{repo}/commits/{sha}/check-runs?per_page=100",
        headers={"Accept": "application/vnd.github+json", "User-Agent": "service-upload-deploy"},
    )
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)["check_runs"]


def verdict(runs: list[dict], prefix: str = "test") -> str:
    """success only when every matching check's latest attempt succeeded."""
    latest: dict[str, dict] = {}
    for run in runs:
        name = run.get("name", "")
        if name.startswith(prefix) and (name not in latest or run["id"] > latest[name]["id"]):
            latest[name] = run
    if not latest or any(r["status"] != "completed" for r in latest.values()):
        return "pending"  # not reported yet, or still running
    return "success" if all(r["conclusion"] == "success" for r in latest.values()) else "failure"


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3):
        print(__doc__.strip().splitlines()[-1].strip(), file=sys.stderr)
        return 2
    repo, sha = argv[0], argv[1]
    prefix = argv[2] if len(argv) == 3 else "test"
    try:
        runs = fetch_check_runs(repo, sha, os.environ.get("GITHUB_TOKEN") or None)
    except Exception as exc:
        print(f"can't read CI status: {exc}", file=sys.stderr)
        return 1
    print(verdict(runs, prefix))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
