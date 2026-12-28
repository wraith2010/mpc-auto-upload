"""Continuous-deployment pieces that can be checked off the container."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

spec = importlib.util.spec_from_file_location("ci_status", ROOT / "deploy" / "ci_status.py")
ci_status = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci_status)


def run(name, status="completed", conclusion="success", id=1):
    return {"name": name, "status": status, "conclusion": conclusion, "id": id}


@pytest.mark.parametrize(
    ("runs", "expect"),
    [
        ([run("test (3.11)"), run("test (3.13)"), run("test (shell)")], "success"),
        ([run("test (3.11)"), run("test (3.13)", "in_progress", None)], "pending"),
        ([run("test (3.11)"), run("test (3.13)", conclusion="failure")], "failure"),
        ([run("test (3.11)", conclusion="cancelled")], "failure"),
        ([], "pending"),  # CI hasn't reported yet
        ([run("build"), run("deploy", conclusion="failure")], "pending"),  # Pages doesn't count either way
        ([run("test (3.11)"), run("deploy", conclusion="failure")], "success"),
        # a re-run that passed supersedes the failed attempt, and vice versa
        ([run("test (3.11)", conclusion="failure", id=1), run("test (3.11)", id=2)], "success"),
        ([run("test (3.11)", id=1), run("test (3.11)", conclusion="failure", id=2)], "failure"),
    ],
)
def test_ci_verdict(runs, expect):
    assert ci_status.verdict(runs, "test") == expect


def test_ci_status_main(monkeypatch, capsys):
    seen = {}

    def fake(repo, sha, token=None):
        seen.update(repo=repo, sha=sha, token=token)
        return [run("test (3.11)")]

    monkeypatch.setattr(ci_status, "fetch_check_runs", fake)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert ci_status.main(["o/r", "abc"]) == 0
    assert capsys.readouterr().out.strip() == "success"
    assert seen == {"repo": "o/r", "sha": "abc", "token": None}


def test_ci_status_network_error_is_not_a_verdict(monkeypatch, capsys):
    def boom(*a, **k):
        raise OSError("no route")

    monkeypatch.setattr(ci_status, "fetch_check_runs", boom)
    assert ci_status.main(["o/r", "abc"]) == 1
    assert capsys.readouterr().out == ""


def test_ci_job_names_match_the_deploy_gate():
    """auto-deploy waits for check runs named test*; every CI job must be one of them."""
    wf = (ROOT / ".github" / "workflows" / "test.yml").read_text().split("\njobs:\n", 1)[1]
    jobs = re.findall(r"^  ([\w-]+):$", wf, re.M)
    names = re.findall(r"^    name: (.+)$", wf, re.M)
    assert len(names) == len(jobs) and all(n.startswith("test") for n in names), (jobs, names)


def test_install_sh_installs_every_unit():
    install = (ROOT / "deploy" / "install.sh").read_text()
    for unit in (ROOT / "systemd").iterdir():
        assert f"systemd/{unit.name}" in install, unit.name


def test_scripts_are_lf_and_executable_shape():
    for name in ("install.sh", "auto-deploy.sh"):
        text = (ROOT / "deploy" / name).read_bytes()
        assert b"\r\n" not in text and text.startswith(b"#!/usr/bin/env bash\n"), name


def test_auto_deploy_reads_whole_script_before_running():
    """install.sh replaces the installed copy mid-run; bash must have parsed it already."""
    lines = (ROOT / "deploy" / "auto-deploy.sh").read_text().rstrip().splitlines()
    assert lines[-2:] == ['main "$@"', "exit $?"]


def test_pipeline_unit_needs_the_watch_folder_but_never_writes_it():
    """Recordings are left where OBS put them, so the share can be mounted read-only."""
    unit = (ROOT / "systemd" / "service-upload.service").read_text()
    rw = next(line for line in unit.splitlines() if line.startswith("ReadWritePaths="))
    mounts = next(line for line in unit.splitlines() if line.startswith("RequiresMountsFor="))
    install = (ROOT / "deploy" / "install.sh").read_text()
    assert 'WATCH_DIR="${WATCH_DIR:-/mnt/mpcstream}"' in install
    assert "/mnt/mpcstream" not in rw.split("=", 1)[1].split()
    assert "/mnt/mpcstream" in mounts.split("=", 1)[1].split()


def test_deploys_leave_the_upload_timer_alone():
    """Someone who stopped uploads must not have them restarted by the next commit."""
    for name in ("install.sh", "auto-deploy.sh"):
        for line in (ROOT / "deploy" / name).read_text(encoding="utf-8").splitlines():
            words = line.split()
            turns_on = words[:2] in (["systemctl", "enable"], ["systemctl", "start"], ["systemctl", "restart"])
            assert not (turns_on and "service-upload.timer" in words), line


def test_the_lock_file_covers_what_pyproject_needs():
    """The container installs only what's locked, so a dependency missing from it would break the deploy."""
    import tomllib

    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    lock = (ROOT / "requirements.lock").read_text(encoding="utf-8")
    locked: dict[str, list[str]] = {}
    for name, version in re.findall(r"^([A-Za-z0-9._-]+)==([^\s;\\]+)", lock, re.M):
        locked.setdefault(canonicalize_name(name), []).append(version)
    for text in project["dependencies"]:
        need = Requirement(text)
        versions = locked.get(canonicalize_name(need.name))
        assert versions and all(need.specifier.contains(v) for v in versions), (text, versions)
    for script in ("deploy/install.sh", ".github/workflows/test.yml"):
        assert "--require-hashes -r" in (ROOT / script).read_text(encoding="utf-8"), script
