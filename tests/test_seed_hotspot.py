"""Tests that FPV_SSID / FPV_PASS given to pi/install.sh persist and reach the Wi-Fi service."""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
from pathlib import Path
from unittest import mock

import pytest

import src.wifi_manager as wifi
from src.config import ConfigManager
from src.seed_hotspot import main as seed_hotspot_main
from src.seed_hotspot import seed_hotspot


def _run_installer_step(data_dir: Path, **env: str) -> subprocess.CompletedProcess[str]:
    """Run what pi/install.sh runs, in-process because conftest.py blocks starting commands."""
    base = {k: v for k, v in os.environ.items() if k not in {"FPV_SSID", "FPV_PASS"}}
    out, err = io.StringIO(), io.StringIO()
    with (
        mock.patch.dict(os.environ, {**base, "FPVFEED_DATA_DIR": str(data_dir), **env}, clear=True),
        contextlib.redirect_stdout(out),
        contextlib.redirect_stderr(err),
    ):
        code = seed_hotspot_main()
    return subprocess.CompletedProcess("src.seed_hotspot", code, out.getvalue(), err.getvalue())


def _hotspot(data_dir: Path) -> tuple[str, str]:
    hs = ConfigManager(data_dir=data_dir).get()["hotspot"]
    return hs["ssid"], hs["password"]


def test_install_values_are_applied_by_wifi_service(tmp_path: Path, monkeypatch):
    res = _run_installer_step(tmp_path, FPV_SSID="MyDrone-Live", FPV_PASS="flyhigh99")
    assert res.returncode == 0, res.stderr
    assert res.stdout.splitlines() == ["MyDrone-Live", "flyhigh99"]

    # What fpvfeed-wifi.service does on start: load the saved config and run setup-hotspot.sh.
    setup_envs = []

    def fake_run(cmd, **kwargs):
        if cmd[0] == "bash":
            setup_envs.append(kwargs["env"])
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(wifi, "is_nmcli_available", lambda: True)
    monkeypatch.setattr(wifi.subprocess, "run", fake_run)
    wifi.apply_network_mode(ConfigManager(data_dir=tmp_path).get())
    assert [(e["FPV_SSID"], e["FPV_PASS"]) for e in setup_envs] == [("MyDrone-Live", "flyhigh99")]


def test_reinstall_keeps_admin_page_changes(tmp_path: Path):
    seed_hotspot(ConfigManager(data_dir=tmp_path), "MyDrone-Live", "flyhigh99")
    ConfigManager(data_dir=tmp_path).update({"hotspot": {"ssid": "AdminName", "password": "adminpass1"}})

    # With the original variables, and with none: the saved values win and are reported back.
    for env in ({"FPV_SSID": "MyDrone-Live", "FPV_PASS": "flyhigh99"}, {}):
        res = _run_installer_step(tmp_path, **env)
        assert res.returncode == 0, res.stderr
        assert res.stdout.splitlines() == ["AdminName", "adminpass1"]
        assert _hotspot(tmp_path) == ("AdminName", "adminpass1")


def test_defaults_are_replaced_after_unrelated_admin_save(tmp_path: Path):
    # Any admin save writes the whole config, so default values on disk are not a user choice.
    ConfigManager(data_dir=tmp_path).update({"overlay": {"pilot_name": "SkyAce"}})
    assert seed_hotspot(ConfigManager(data_dir=tmp_path), "MyDrone-Live", "flyhigh99") == []
    assert _hotspot(tmp_path) == ("MyDrone-Live", "flyhigh99")
    assert ConfigManager(data_dir=tmp_path).get()["overlay"]["pilot_name"] == "SkyAce"


def test_name_and_password_are_independent(tmp_path: Path):
    mgr = ConfigManager(data_dir=tmp_path)
    mgr.update({"hotspot": {"ssid": "AdminName"}})
    assert seed_hotspot(mgr, "MyDrone-Live", "flyhigh99") == ["ssid"]
    assert _hotspot(tmp_path) == ("AdminName", "flyhigh99")


def test_no_variables_writes_nothing(tmp_path: Path):
    res = _run_installer_step(tmp_path)
    assert res.stdout.splitlines() == ["FPV-Live", "fpv12345"]
    assert not (tmp_path / "config.json").exists()


@pytest.mark.parametrize(
    "env",
    [{"FPV_PASS": "short"}, {"FPV_PASS": "x" * 64}, {"FPV_SSID": "n" * 33}, {"FPV_SSID": "a\nwpa=0"}],
)
def test_unusable_values_stop_the_install(tmp_path: Path, env: dict[str, str]):
    res = _run_installer_step(tmp_path, **env)
    assert res.returncode == 1
    assert "ERROR: FPV_" in res.stderr
    assert not (tmp_path / "config.json").exists()
