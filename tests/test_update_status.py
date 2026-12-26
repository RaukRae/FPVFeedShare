"""Tests for starting an update from /admin and reading its result."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src import server
from src.server import create_app

from test_server import _claim

URL = "/api/system/update/status"


def _zip(name: str) -> dict:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(name, "# ok")
    return {"file": ("FPVFeedShare-main.zip", buf.getvalue(), "application/zip")}


def _save(tmp_path: Path, state: str, when: float, update_id: str = "abc") -> None:
    (tmp_path / "update-status.json").write_text(
        json.dumps({"id": update_id, "state": state, "message": "msg", "time": int(when)})
    )


@pytest.fixture
def fake_pi(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list:
    """Redirect the server's fixed Pi paths into tmp_path and record what it would run."""
    real_path = Path
    host = tmp_path / "host"
    (host / "opt/fpvfeedshare/pi").mkdir(parents=True)
    (host / "tmp").mkdir()
    (host / "opt/fpvfeedshare/pi/apply-update.sh").write_text("# script")

    def fake_path(value, *rest):
        if str(value).startswith(("/opt/fpvfeedshare", "/tmp/fpvfeed-")):
            return real_path(str(host) + str(value))
        return real_path(value, *rest)

    commands: list = []
    monkeypatch.setattr(server, "Path", fake_path)
    monkeypatch.setattr(shutil, "which", lambda cmd, *a, **k: f"/fake/{cmd}")
    monkeypatch.setattr(subprocess, "run", lambda cmd, **k: commands.append(cmd))
    return commands


def test_upload_starts_the_updater_and_result_survives_a_restart(tmp_path: Path, fake_pi: list):
    data = tmp_path / "data"
    owner = _claim(create_app(data_dir=data, start_ingest=False))
    assert owner.get(URL).json()["state"] == "none"

    body = owner.post("/api/system/update/upload", files=_zip("FPVFeedShare-main/src/server.py")).json()
    assert body["applied_live"] is True
    assert fake_pi[0][0] == "/fake/systemd-run"
    assert fake_pi[0][-1] == body["update_id"]
    assert owner.get(URL).json()["state"] == "running"

    # A second upload must not disturb the first one.
    again = owner.post("/api/system/update/upload", files=_zip("src/server.py"))
    assert again.status_code == 409
    assert len(fake_pi) == 1

    # After the restart nobody is signed in, but the page still knows its update id.
    _save(data, "succeeded", time.time(), body["update_id"])
    page = TestClient(create_app(data_dir=data, start_ingest=False))
    r = page.get(URL, params={"id": body["update_id"]})
    assert r.json()["state"] == "succeeded"
    assert "id" not in r.json()


def test_upload_reports_an_updater_that_cannot_start(tmp_path: Path, fake_pi: list, monkeypatch):
    def refuse(cmd, **kwargs):
        raise subprocess.CalledProcessError(1, cmd, stderr="Failed to start transient unit")

    monkeypatch.setattr(subprocess, "run", refuse)
    owner = _claim(create_app(data_dir=tmp_path / "data", start_ingest=False))
    r = owner.post("/api/system/update/upload", files=_zip("src/server.py"))
    assert r.status_code == 500
    assert owner.get(URL).json()["state"] == "failed"


def test_status_needs_admin_or_the_update_id(tmp_path: Path):
    app = create_app(data_dir=tmp_path, start_ingest=False)
    stranger = TestClient(app)
    for saved_id in ("abc", ""):
        _save(tmp_path, "succeeded", time.time(), saved_id)
        assert stranger.get(URL).status_code == 401
        assert stranger.get(URL, params={"id": "wrong"}).status_code == 401


def test_interrupted_update_becomes_failed(tmp_path: Path):
    owner = _claim(create_app(data_dir=tmp_path, start_ingest=False))
    _save(tmp_path, "running", time.time() - server.UPDATE_STALE_SECONDS - 5)
    assert owner.get(URL).json()["state"] == "failed"


def test_unreadable_status_file_does_not_break_the_page(tmp_path: Path):
    owner = _claim(create_app(data_dir=tmp_path, start_ingest=False))
    (tmp_path / "update-status.json").write_text("{broken")
    assert owner.get(URL).json()["state"] == "none"


def test_too_deeply_nested_archive_is_rejected_at_upload(tmp_path: Path):
    owner = _claim(create_app(data_dir=tmp_path, start_ingest=False))
    assert owner.post("/api/system/update/upload", files=_zip("a/b/src/server.py")).status_code == 400
