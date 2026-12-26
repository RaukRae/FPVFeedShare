"""Tests for the Argon ONE fan daemon and its admin page status. No I2C hardware is needed."""

from __future__ import annotations

import importlib.util
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src import case_fan
from src.server import create_app

DAEMON_PATH = Path(__file__).resolve().parent.parent / "pi" / "argon_daemon.py"


class FakeCase:
    """Records speeds sent to the case, and can stop answering."""

    def __init__(self) -> None:
        self.sent: list[int] = []
        self.answers = True

    def write(self, speed: int) -> bool:
        if self.answers:
            self.sent.append(speed)
        return self.answers


@pytest.fixture
def daemon(tmp_path: Path, monkeypatch):
    spec = importlib.util.spec_from_file_location("argon_daemon", DAEMON_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.case = FakeCase()
    monkeypatch.setattr(module, "_write_fan", module.case.write)
    monkeypatch.setattr(module, "_run_quiet", lambda *cmd: None)
    monkeypatch.setattr(module.time, "sleep", lambda _s: None)
    for name in ("I2C_DEVICE", "THERMAL_PATH", "MODULES_FILE", "STATUS_FILE", "TEST_REQUEST_FILE"):
        monkeypatch.setattr(module, name, tmp_path / name.lower())
    monkeypatch.setattr(module, "BOOT_CONFIGS", (tmp_path / "config.txt",))
    monkeypatch.setattr(case_fan, "STATUS_FILE", module.STATUS_FILE)
    monkeypatch.setattr(case_fan, "TEST_REQUEST_FILE", module.TEST_REQUEST_FILE)
    module.I2C_DEVICE.touch()
    module.THERMAL_PATH.write_text("45000\n")
    return module


def _step(fan, module, temp: float | None = None) -> None:
    if temp is not None:
        module.THERMAL_PATH.write_text(str(int(temp * 1000)))
    fan._next_check = 0.0
    fan.step()


def test_paths_match_between_daemon_and_server():
    source = DAEMON_PATH.read_text(encoding="utf-8")
    assert f'STATUS_FILE = Path("{case_fan.STATUS_FILE.as_posix()}")' in source
    assert f'TEST_REQUEST_FILE = Path("{case_fan.TEST_REQUEST_FILE.as_posix()}")' in source


def test_fan_shows_itself_at_start_then_follows_temperature(daemon):
    fan = daemon.FanController()
    _step(fan, daemon, 45)
    assert daemon.case.sent == [100, 0]
    assert case_fan.fan_status()["state"] == "ok"

    daemon.case.sent.clear()
    _step(fan, daemon, 52)
    assert daemon.case.sent == [100, 30], "a stopped fan needs a push to start at low speed"
    _step(fan, daemon, 61)
    _step(fan, daemon, 70)
    assert daemon.case.sent[2:] == [55, 100]
    assert case_fan.fan_status()["speed"] == 100


def test_fan_does_not_flutter_around_a_step(daemon):
    assert daemon._target_fan_speed(49, 0) == 0
    assert daemon._target_fan_speed(49, 30) == 30
    assert daemon._target_fan_speed(45, 30) == 0
    assert daemon._target_fan_speed(58, 100) == 55


def test_case_that_stops_answering_is_reported_and_found_again(daemon):
    fan = daemon.FanController()
    daemon.case.answers = False
    _step(fan, daemon, 60)
    assert case_fan.fan_status()["state"] == "no_case"

    daemon.case.answers = True
    _step(fan, daemon)
    assert case_fan.fan_status()["state"] == "ok"

    daemon.case.answers = False
    _step(fan, daemon)
    assert case_fan.fan_status()["state"] == "no_case"


def test_missing_i2c_is_enabled_once_for_the_next_boot(daemon):
    daemon.I2C_DEVICE.unlink()
    config = daemon.BOOT_CONFIGS[0]
    config.write_text("[pi5]\ndtparam=i2c_arm=on")
    fan = daemon.FanController()
    _step(fan, daemon)
    _step(fan, daemon)
    assert case_fan.fan_status()["state"] == "no_i2c"
    text = config.read_text()
    assert text.endswith("\n[all]\ndtparam=i2c_arm=on\n")
    assert text.count("[all]") == 1


def test_admin_can_test_the_fan(daemon, tmp_path: Path):
    app = create_app(data_dir=tmp_path / "data", start_ingest=False)
    owner = TestClient(app)
    assert owner.get("/api/system/fan").status_code == 401
    assert owner.post("/api/system/fan/test").status_code == 401
    code = app.state.config_manager.get_setup_code()
    owner.post("/api/admin/setup", json={"setup_code": code, "new_password": "skyline-42"})

    assert owner.get("/api/system/fan").json()["state"] == "not_running"
    assert owner.post("/api/system/fan/test").status_code == 409

    fan = daemon.FanController()
    _step(fan, daemon, 45)
    daemon.case.sent.clear()
    assert owner.post("/api/system/fan/test").status_code == 200
    fan.step()  # Runs at once, without waiting for the next temperature check.
    assert daemon.case.sent == [100, 0]
    assert not daemon.TEST_REQUEST_FILE.exists()


def test_old_status_counts_as_not_running(daemon):
    daemon.STATUS_FILE.write_text(
        json.dumps({"state": "ok", "speed": 30, "temp_c": 50, "updated": time.monotonic() - 91})
    )
    assert case_fan.fan_status()["state"] == "not_running"
