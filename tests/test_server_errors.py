"""Regression tests for internal server errors, mostly with several admin panels open at once."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import src.server as server
from src.config import ConfigManager
from src.ingest_manager import IngestManager

LOGO = b"not really a png, but the server only checks the extension"
ADMIN_PASSWORD = "skyline-42"


def _client(tmp_path: Path) -> TestClient:
    app = server.create_app(data_dir=tmp_path, start_ingest=False)
    client = TestClient(app, raise_server_exceptions=False)
    mgr = app.state.config_manager
    if not mgr.is_admin_password_set():
        body = {"setup_code": mgr.get_setup_code(), "new_password": ADMIN_PASSWORD}
        assert client.post("/api/admin/setup", json=body).status_code == 200
    return client


def test_logo_replaced_while_another_device_loads_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    client = _client(tmp_path)
    url = client.post("/api/assets/logo", files={"file": ("a.png", LOGO, "image/png")}).json()["url"]
    ok = client.get(url)
    assert (ok.status_code, ok.content, ok.headers["content-type"]) == (200, LOGO, "image/png")

    # The file vanishes right after the server has seen that it exists.
    real_exists = Path.exists

    def exists_then_delete(self: Path, **kwargs) -> bool:
        found = real_exists(self, **kwargs)
        if self.parent.name == "assets":
            self.unlink(missing_ok=True)
        return found

    monkeypatch.setattr(Path, "exists", exists_then_delete)
    assert client.get(url).status_code in (200, 404)
    (tmp_path / "assets" / Path(url).name).unlink(missing_ok=True)
    assert client.get(url).status_code == 404
    assert client.get(f"/assets/{'a' * 300}.png").status_code == 404


def test_wifi_scan_does_not_freeze_other_devices(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    scanning = threading.Event()
    finish = threading.Event()
    scans: list[int] = []

    def slow_scan() -> list[dict]:
        scans.append(1)
        scanning.set()
        finish.wait(10)
        return [{"ssid": "FieldNet", "signal": 80, "security": "WPA2"}]

    monkeypatch.setattr(server, "scan_wifi_networks", slow_scan)
    with _client(tmp_path) as client, ThreadPoolExecutor() as pool:
        first = pool.submit(client.get, "/api/network/scan")
        try:
            assert scanning.wait(5)
            second = pool.submit(client.get, "/api/network/scan")
            # Other pages keep working while the scan is still running.
            assert pool.submit(client.get, "/api/config").result(timeout=5).status_code == 200
            assert pool.submit(client.get, "/api/status").result(timeout=5).status_code == 200
            time.sleep(0.3)  # let the second scan request reach the server
        finally:
            finish.set()
        assert first.result(5).json()["networks"] == second.result(5).json()["networks"]
        assert len(scans) == 1


def test_viewer_count_is_shared_between_devices(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    ingest = IngestManager(ConfigManager(data_dir=tmp_path))
    queries: list[int] = []
    monkeypatch.setattr(ingest, "_query_mediamtx_viewers", lambda port: queries.append(port) or 3)
    assert [ingest.get_status()["viewer_count"] for _ in range(5)] == [3] * 5
    assert queries == [9997]


@pytest.mark.parametrize(
    "body",
    [
        '{"overlay": "x"}',
        '{"hotspot": null}',
        '{"overlay": {"logo_size_px": 1e999}}',
        '{"hotspot": {"ssid": "\\ud83d"}}',
        '{"hotspot": {"password": "drone-\\ud83d-club"}}',
        '{"stream": {"mediamtx_api_port": "x"}}',
        '{"extra": NaN}',
    ],
)
def test_odd_settings_never_break_later_requests(tmp_path: Path, body: str):
    client = _client(tmp_path)
    headers = {"Content-Type": "application/json"}
    assert client.put("/api/config", content=body, headers=headers).status_code == 200
    for fresh in (client, _client(tmp_path)):  # also after a restart, from the saved file
        for path in ("/api/config", "/api/status", "/api/qr/wifi.svg"):
            assert fresh.get(path).status_code == 200, path


def test_unexpected_errors_name_the_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    client = _client(tmp_path)

    def disk_full(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Path, "write_bytes", disk_full)
    resp = client.post("/api/assets/logo", files={"file": ("a.png", LOGO, "image/png")})
    assert resp.status_code == 500
    assert resp.json()["detail"] == "Internal server error: No space left on device"
