"""Runs the real pi/apply-update.sh in a scratch folder, with systemctl and curl replaced."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "pi" / "apply-update.sh"

pytestmark = pytest.mark.skipif(os.name != "posix", reason="The updater is a Linux script")


def _write_archive(path: Path, prefix: str, files: dict[str, str]) -> Path:
    tree = path.parent / f"{path.name}-tree"
    for name, text in files.items():
        target = tree / prefix / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    members = sorted(p for p in tree.rglob("*") if p.is_file())
    if path.name.endswith(".zip"):
        with zipfile.ZipFile(path, "w") as zf:
            for p in members:
                zf.write(p, p.relative_to(tree))
    else:
        with tarfile.open(path, "w:gz") as tf:
            for p in members:
                tf.add(p, p.relative_to(tree))
    return path


NEW_FILES = {
    "src/server.py": "# new",
    "src/__init__.py": 'APP_VERSION = "9.9.9"\n',
    "web/new.txt": "new",
    "pi/systemd/fpvfeed-server.service": "[Service]\n",
}


class Pi:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.install = root / "opt/fpvfeedshare"
        self.bin = root / "bin"
        for d in (self.install / "src", self.install / "data", self.bin, root / "tmp", root / "etc/systemd/system"):
            d.mkdir(parents=True)
        (self.install / "src/server.py").write_text("# old")
        (self.install / "data/config.json").write_text("{}")
        self.stub("systemctl", 'echo "$*" >> "$FPVFEED_UPDATE_ROOT/systemctl.log"')
        self.stub("curl", "exit 0")
        self.stub("sleep", "exit 0")

    def stub(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)

    def update(self, archive: Path) -> tuple[int, dict]:
        env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "TMPDIR": str(self.root / "tmp"),
            "FPVFEED_UPDATE_ROOT": str(self.root),
        }
        proc = subprocess.run([shutil.which("bash"), str(SCRIPT), str(archive), "id-1"], env=env, timeout=60)
        return proc.returncode, json.loads((self.install / "data/update-status.json").read_text())


@pytest.fixture
def pi(tmp_path: Path) -> Pi:
    return Pi(tmp_path / "pi")


@pytest.mark.parametrize("prefix", ["", "FPVFeedShare-main"])
@pytest.mark.parametrize("name", ["update.zip", "update.tar.gz"])
def test_installs_flat_and_github_archives(pi: Pi, tmp_path: Path, name: str, prefix: str):
    code, status = pi.update(_write_archive(tmp_path / name, prefix, NEW_FILES))
    assert code == 0
    assert status["id"] == "id-1"
    assert status["state"] == "succeeded"
    assert "9.9.9" in status["message"]
    assert (pi.install / "src/server.py").read_text() == "# new"
    assert (pi.install / "web/new.txt").exists()
    assert (pi.install / "data/config.json").read_text() == "{}"
    assert (pi.root / "etc/systemd/system/fpvfeed-server.service").exists()
    assert "restart fpvfeed-server.service" in (pi.root / "systemctl.log").read_text()


def test_reports_an_archive_without_the_server(pi: Pi, tmp_path: Path):
    code, status = pi.update(_write_archive(tmp_path / "update.zip", "x", {"README.md": "hi"}))
    assert code != 0
    assert status["state"] == "failed"
    assert "src/server.py" in status["message"]
    assert (pi.install / "src/server.py").read_text() == "# old"
    assert not (pi.root / "systemctl.log").exists()


def test_reports_a_damaged_archive(pi: Pi, tmp_path: Path):
    archive = tmp_path / "update.zip"
    archive.write_bytes(b"not a zip")
    code, status = pi.update(archive)
    assert code != 0
    assert status == {**status, "state": "failed", "message": "The update stopped while unpacking the archive."}


def test_reports_a_new_version_that_does_not_start(pi: Pi, tmp_path: Path):
    pi.stub("curl", "exit 7")
    code, status = pi.update(_write_archive(tmp_path / "update.zip", "x", NEW_FILES))
    assert code != 0
    assert status["state"] == "failed"
    assert "did not start" in status["message"]
