"""FastAPI endpoint tests for FPVFeedShare."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src import APP_VERSION, server
from src.config import ConfigManager
from src.server import create_app

# Minimal valid 1x1 transparent PNG
TINY_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082"
)


ADMIN_PASSWORD = "skyline-42"


def _claim(app) -> TestClient:
    """Finish first-time setup and return the signed-in owner."""
    owner = TestClient(app)
    code = app.state.config_manager.get_setup_code()
    r = owner.post("/api/admin/setup", json={"setup_code": code, "new_password": ADMIN_PASSWORD})
    assert r.status_code == 200
    return owner


def _make_client(tmp_path: Path) -> TestClient:
    return _claim(create_app(data_dir=tmp_path, start_ingest=False))


def test_html_pages_render(tmp_path: Path):
    client = _make_client(tmp_path)
    for route, needle in [
        ("/", "fpv-video"),
        ("/hdmi", "qr-hud"),
        ("/admin", "FPVFeedShare Admin"),
    ]:
        r = client.get(route)
        assert r.status_code == 200
        assert needle in r.text


def test_pages_link_scripts_by_content(tmp_path: Path, monkeypatch):
    static = tmp_path / "static"
    static.mkdir()
    monkeypatch.setattr(server, "STATIC_DIR", static)
    client = TestClient(create_app(data_dir=tmp_path / "data", start_ingest=False))

    def script_url() -> str:
        page = client.get("/")
        assert page.headers["cache-control"] == "no-cache"
        return re.search(r'src="(/static/overlay\.js[^"]*)"', page.text)[1]

    (static / "overlay.js").write_text("old")
    before = script_url()
    assert client.get(before).text == "old"
    assert script_url() == before
    (static / "overlay.js").write_text("new")
    assert script_url() != before


def test_config_status_and_qr_endpoints(tmp_path: Path):
    client = _make_client(tmp_path)

    r_cfg = client.get("/api/config")
    assert r_cfg.status_code == 200
    assert r_cfg.json()["stream"]["preset"] == "friends"
    assert r_cfg.json()["hotspot"]["effective_ip"]

    r_put = client.put(
        "/api/config",
        json={"stream": {"preset": "gathering"}, "overlay": {"pilot_name": "RotorX"}},
    )
    assert r_put.status_code == 200
    assert r_put.json()["config"]["stream"]["preset"] == "gathering"
    assert r_put.json()["config"]["overlay"]["pilot_name"] == "RotorX"

    r_st = client.get("/api/status")
    assert r_st.status_code == 200
    assert "state" in r_st.json()
    assert r_st.json()["version"] == APP_VERSION

    r_wifi = client.get("/api/qr/wifi.svg")
    assert r_wifi.status_code == 200
    assert "image/svg+xml" in r_wifi.headers["content-type"]
    assert "<svg" in r_wifi.text

    r_viewer = client.get("/api/qr/viewer.svg")
    assert r_viewer.status_code == 200
    assert "<svg" in r_viewer.text


def test_logo_and_frame_upload_lifecycle(tmp_path: Path):
    client = _make_client(tmp_path)

    # Logo upload -> fetch -> delete
    r_up = client.post("/api/assets/logo", files={"file": ("my_logo.png", TINY_PNG, "image/png")})
    assert r_up.status_code == 200
    logo_url = r_up.json()["url"]
    assert client.get(logo_url).status_code == 200

    r_del = client.delete("/api/assets/logo")
    assert r_del.status_code == 200
    assert r_del.json()["config"]["overlay"]["logo_filename"] == ""
    assert client.get(logo_url).status_code == 404

    # Frame upload sets frame_style to custom -> delete reverts to corners
    r_fup = client.post("/api/assets/frame", files={"file": ("overlay.png", TINY_PNG, "image/png")})
    assert r_fup.status_code == 200
    assert r_fup.json()["config"]["overlay"]["frame_style"] == "custom"
    frame_url = r_fup.json()["url"]
    assert client.get(frame_url).status_code == 200

    r_fdel = client.delete("/api/assets/frame")
    assert r_fdel.status_code == 200
    assert r_fdel.json()["config"]["overlay"]["frame_style"] == "corners"

    # Reject disallowed extension
    r_bad = client.post("/api/assets/logo", files={"file": ("bad.exe", b"nope", "application/octet-stream")})
    assert r_bad.status_code == 400


def test_first_time_setup_needs_the_code(tmp_path: Path):
    app = create_app(data_dir=tmp_path, start_ingest=False)
    guest = TestClient(app)
    code = app.state.config_manager.get_setup_code()

    # Before setup, a guest on the Wi-Fi can watch but not administer.
    assert guest.get("/api/admin/auth").json() == {"password_set": False, "authenticated": False}
    assert guest.put("/api/config", json={"stream": {"preset": "gathering"}}).status_code == 401
    assert guest.post("/api/admin/password", json={"new_password": "guest-pass"}).status_code == 401
    assert guest.post("/api/admin/login", json={"password": ""}).status_code == 409
    assert guest.get("/api/status").status_code == 200

    # The code never leaves the Pi: not in the public config, and only its own screen may ask for it.
    assert code not in guest.get("/api/config").text
    assert guest.get("/api/admin/setup-code").status_code == 403
    kiosk = TestClient(app, client=("127.0.0.1", 50000))
    assert kiosk.get("/api/admin/setup-code").json() == {"setup_code": code}

    def setup(setup_code: str, password: str) -> int:
        body = {"setup_code": setup_code, "new_password": password}
        return guest.post("/api/admin/setup", json=body).status_code

    assert setup("", "guest-pass") == 401
    assert setup("AAAA-AAAA", "guest-pass") == 401
    assert setup(code, "short") == 400
    assert setup(code, "fpv12345") == 400
    assert not app.state.config_manager.is_admin_password_set()

    # Forgiving about case and dashes; works once.
    assert setup(code.lower().replace("-", " "), ADMIN_PASSWORD) == 200
    assert guest.put("/api/config", json={"overlay": {"pilot_name": "Owner"}}).status_code == 200
    assert setup(code, "second-owner") == 409
    assert kiosk.get("/api/admin/setup-code").json() == {"setup_code": ""}


def test_admin_password_protection(tmp_path: Path):
    app = create_app(data_dir=tmp_path, start_ingest=False)
    owner = _claim(app)
    stranger = TestClient(app)

    # Public config never exposes hash or salt
    assert stranger.get("/api/config").json()["admin"] == {"password_set": True}

    # PUT /api/config cannot tamper with admin section
    r_tamper = owner.put("/api/config", json={"admin": {"password_hash": "", "password_salt": ""}})
    assert r_tamper.status_code == 200
    assert r_tamper.json()["config"]["admin"] == {"password_set": True}

    # Stranger is blocked from all mutating endpoints
    assert stranger.get("/api/admin/auth").json() == {"password_set": True, "authenticated": False}
    assert stranger.put("/api/config", json={"stream": {"preset": "gathering"}}).status_code == 401
    assert stranger.post("/api/restart").status_code == 401
    assert stranger.post("/api/assets/logo", files={"file": ("x.png", TINY_PNG, "image/png")}).status_code == 401
    assert stranger.post("/api/admin/password", json={"new_password": "new-password"}).status_code == 401
    assert stranger.get("/api/system/ssh").status_code == 401
    assert stranger.post("/api/system/ssh", json={"password": "new-password"}).status_code == 401

    # Wrong password rejected, correct password accepted
    assert stranger.post("/api/admin/login", json={"password": "wrong"}).status_code == 401
    assert stranger.post("/api/admin/login", json={"password": ADMIN_PASSWORD}).status_code == 200
    assert stranger.put("/api/config", json={"overlay": {"pilot_name": "AuthedPilot"}}).status_code == 200

    # Logout revokes session
    assert stranger.post("/api/admin/logout").status_code == 200
    assert stranger.put("/api/config", json={"overlay": {"pilot_name": "No"}}).status_code == 401

    def change(current: str, new: str) -> int:
        body = {"current_password": current, "new_password": new}
        return owner.post("/api/admin/password", json=body).status_code

    # Changing needs the current password; protection cannot be removed or weakened
    assert change("wrong", "new-password") == 401
    assert change(ADMIN_PASSWORD, "") == 400
    assert change(ADMIN_PASSWORD, "short") == 400
    assert change(ADMIN_PASSWORD, "fpv12345") == 400
    assert change(ADMIN_PASSWORD, "new-password") == 200

    # The hotspot password, which guests get, cannot be set to the admin password
    hotspot = {"hotspot": {"password": "new-password"}}
    assert owner.put("/api/config", json=hotspot).status_code == 400
    assert owner.post("/api/network/apply", json=hotspot).status_code == 400
    assert owner.put("/api/config", json={"hotspot": {"password": "guest-wifi"}}).status_code == 200


def test_short_admin_password_from_older_version_still_works(tmp_path: Path):
    ConfigManager(data_dir=tmp_path).set_admin_password("lock")
    app = create_app(data_dir=tmp_path, start_ingest=False)
    assert app.state.config_manager.get_setup_code() == ""
    owner = TestClient(app)
    assert owner.post("/api/admin/login", json={"password": "lock"}).status_code == 200
    assert owner.put("/api/config", json={"overlay": {"pilot_name": "Owner"}}).status_code == 200


def test_network_endpoints_and_auth(tmp_path: Path):
    app = create_app(data_dir=tmp_path, start_ingest=False)
    owner = _claim(app)
    stranger = TestClient(app)

    r_st = owner.get("/api/network/status")
    assert r_st.status_code == 200
    assert "nmcli_available" in r_st.json()

    r_scan = owner.get("/api/network/scan")
    assert r_scan.status_code == 200
    assert isinstance(r_scan.json()["networks"], list)

    r_apply = owner.post(
        "/api/network/apply",
        json={"network": {"mode": "client", "client_ssid": "FieldNet", "client_password": "pw123", "fallback_to_hotspot": True}},
    )
    assert r_apply.status_code == 200
    net_cfg = r_apply.json()["config"]["network"]
    assert net_cfg["mode"] == "client"
    assert net_cfg["client_password"] == ""
    assert net_cfg["client_password_set"] is True
    assert net_cfg["show_wifi_qr"] is False

    # In client mode, Wi-Fi QR is hidden (404) while viewer QR remains available (200)
    assert owner.get("/api/qr/wifi.svg").status_code == 404
    assert owner.get("/api/qr/wifi.png").status_code == 404
    assert owner.get("/api/qr/viewer.svg").status_code == 200

    # Back to hotspot mode -> Wi-Fi QR is available again
    assert owner.post("/api/network/apply", json={"network": {"mode": "hotspot"}}).status_code == 200
    assert owner.get("/api/qr/wifi.svg").status_code == 200

    # Lock admin and verify network endpoints are protected
    assert stranger.get("/api/network/status").status_code == 401
    assert stranger.get("/api/network/scan").status_code == 401
    assert stranger.post("/api/network/apply", json={"network": {"mode": "hotspot"}}).status_code == 401


def test_system_power_endpoint_and_auth(tmp_path: Path):
    app = create_app(data_dir=tmp_path, start_ingest=False)
    owner = _claim(app)
    stranger = TestClient(app)

    assert owner.post("/api/system/power", json={"action": "explode"}).status_code == 400
    r_sd = owner.post("/api/system/power", json={"action": "shutdown"})
    assert r_sd.status_code == 200
    assert r_sd.json()["ok"] is True
    assert r_sd.json()["applied_live"] is False

    assert stranger.post("/api/system/power", json={"action": "shutdown"}).status_code == 401


@pytest.mark.skipif(
    os.name != "posix" or not Path("/sys").exists(), reason="live power control is Linux-only"
)
@pytest.mark.parametrize(("action", "verb"), [("shutdown", "poweroff"), ("reboot", "reboot")])
def test_system_power_runs_systemctl(tmp_path: Path, monkeypatch, action: str, verb: str):
    commands: list[list[str]] = []
    called = threading.Event()

    def fake_run(cmd, **_kwargs):
        commands.append(cmd)
        called.set()

    monkeypatch.setattr(shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(subprocess, "run", fake_run)

    r = _make_client(tmp_path).post("/api/system/power", json={"action": action})
    assert r.status_code == 200
    assert r.json()["applied_live"] is True

    # The command runs from a delayed background thread; wait while the mock is still in place.
    assert called.wait(timeout=5)
    assert commands == [["/fake/systemctl", verb]]


def test_system_update_upload_and_auth(tmp_path: Path):
    import io
    import zipfile

    app = create_app(data_dir=tmp_path, start_ingest=False)
    owner = _claim(app)
    stranger = TestClient(app)

    # Reject non-archive extension
    assert owner.post("/api/system/update/upload", files={"file": ("bad.txt", b"hi", "text/plain")}).status_code == 400

    # Reject zip missing src/server.py
    bad_buf = io.BytesIO()
    with zipfile.ZipFile(bad_buf, "w") as zf:
        zf.writestr("README.md", "nope")
    assert owner.post(
        "/api/system/update/upload",
        files={"file": ("bad.zip", bad_buf.getvalue(), "application/zip")},
    ).status_code == 400

    # Accept valid GitHub-style zip containing <repo>/src/server.py
    good_buf = io.BytesIO()
    with zipfile.ZipFile(good_buf, "w") as zf:
        zf.writestr("FPVFeedShare-main/src/server.py", "# ok")
    r_ok = owner.post(
        "/api/system/update/upload",
        files={"file": ("update.zip", good_buf.getvalue(), "application/zip")},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["ok"] is True
    assert r_ok.json()["applied_live"] is False

    # Enforce admin auth
    assert stranger.post(
        "/api/system/update/upload",
        files={"file": ("update.zip", good_buf.getvalue(), "application/zip")},
    ).status_code == 401
