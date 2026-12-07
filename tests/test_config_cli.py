from __future__ import annotations

import subprocess
import sys
from datetime import time
from pathlib import Path

import pytest
import yaml

from service_upload import cli
from service_upload.config import ConfigError, config_from_dict, load_config
from service_upload.state import StateStore

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "config.example.yaml"


def test_example_config_loads_with_expected_defaults():
    cfg = load_config(EXAMPLE)
    assert cfg.schedule.service_weekday == 6
    assert cfg.schedule.service_time == time(10, 30)
    assert cfg.schedule.pre_cut_seconds == 60
    assert "/PATH/TO/" in cfg.paths.watch_dir.as_posix()


def test_example_config_has_no_real_paths():
    text = EXAMPLE.read_text(encoding="utf-8")
    for real in ("/srv/video", "/mnt/mpcstream", "/var/lib/service-upload", "svcupload"):
        assert real not in text


def test_example_config_and_dataclass_defaults_agree():
    """The example documents the defaults; keep them in sync."""
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    minimal = {"paths": raw["paths"], "youtube": {k: raw["youtube"][k] for k in ("client_secrets", "token")}}
    full, bare = load_config(EXAMPLE), config_from_dict(minimal)
    assert full.schedule == bare.schedule
    assert full.render == bare.render
    assert full.watch == bare.watch


def test_unquoted_time_is_parsed():
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["schedule"]["service_time"] = yaml.safe_load("10:30")  # YAML 1.1 sexagesimal -> 630
    assert config_from_dict(raw).schedule.service_time == time(10, 30)


def test_unknown_key_rejected():
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["youtube"]["privacy"] = "public"
    with pytest.raises(ConfigError, match="privacy"):
        config_from_dict(raw)


def test_missing_path_rejected():
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    del raw["paths"]["intro_clip"]
    with pytest.raises(ConfigError, match="intro_clip"):
        config_from_dict(raw)


def test_help_via_entry_module():
    out = subprocess.run([sys.executable, "-m", "service_upload", "--help"], capture_output=True, text=True)
    assert out.returncode == 0
    assert "run" in out.stdout and "release" in out.stdout


def test_bad_config_path_exits_2(tmp_path, capsys):
    assert cli.main(["-c", str(tmp_path / "missing.yaml"), "status"]) == 2


def test_status_on_empty_state(tmp_path, capsys):
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["paths"]["state_file"] = str(tmp_path / "state.json")
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(yaml.safe_dump(raw), encoding="utf-8")
    assert cli.main(["-c", str(cfg_file), "status"]) == 0
    assert "no recordings" in capsys.readouterr().out


def test_state_store_roundtrip_is_atomic(tmp_path):
    s = StateStore(tmp_path / "s" / "state.json")
    s.update("a.mp4", stage="seen", size=3)
    assert not (tmp_path / "s" / "state.json.tmp").exists()
    assert StateStore(tmp_path / "s" / "state.json").get("a.mp4")["size"] == 3


def test_preroll_reference_is_optional():
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    assert "preroll_reference" not in raw["paths"]  # the example learns the loop
    assert config_from_dict(raw).paths.preroll_reference is None
    raw["paths"]["preroll_reference"] = None
    assert config_from_dict(raw).paths.preroll_reference is None
    raw["paths"]["preroll_reference"] = "/x/preroll.mp4"
    assert config_from_dict(raw).paths.preroll_reference == Path("/x/preroll.mp4")


def test_old_config_with_done_dir_still_loads():
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    assert "done_dir" not in raw["paths"]
    raw["paths"]["done_dir"] = "/x/done"  # configs written before originals stopped moving
    cfg = config_from_dict(raw)
    assert cfg.watch.max_age_days == 7


@pytest.mark.parametrize("bad", [-1, "ten", None, True])
def test_bad_daily_limit(bad):
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    assert config_from_dict(raw).youtube.daily_limit == 10
    raw["youtube"]["daily_limit"] = bad
    with pytest.raises(ConfigError, match="daily_limit"):
        config_from_dict(raw)
