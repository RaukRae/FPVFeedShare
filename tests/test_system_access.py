"""Tests for the SSH default-password check and the boot partition files."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from src import system_access
from src.config import ConfigManager

# yescrypt (Raspberry Pi OS default) and SHA-512 hashes of "fpv12345", and yescrypt of "my-own-password".
YESCRYPT_DEFAULT = "$y$j9T$eJ3k.C3VJhrnrdcWo.vTe/$3AqmCgeUwKObnRywcyPc6Qq5tUEN9LEw2EMbfRYe4P2"
SHA512_DEFAULT = "$6$4isviFn7XBmQUOdd$wDklfSkEjLGbXhYEMZBOiDVX8cZrYgtZEgJM3dJpjrz6QA.RMEpa1xzb0uQI0EEALd2yefWA8oMOuQDXeP4Hv."
YESCRYPT_OTHER = "$y$j9T$VKB7xvwuLaUapO4X6embd1$VPmEAqrpBlsbaCi1b4N4fbw0U5vNIZbr/1B.jge8UP5"


@pytest.fixture
def boot(tmp_path: Path, monkeypatch) -> Path:
    boot_dir = tmp_path / "boot"
    boot_dir.mkdir()
    monkeypatch.setattr(system_access, "_boot_dir", lambda: boot_dir)
    return boot_dir


def test_only_public_default_passwords_are_locked(tmp_path: Path, monkeypatch):
    pytest.importorskip("pwd")
    shadow = tmp_path / "shadow"
    shadow.write_text(
        f"root:*:1::::::\npi:{YESCRYPT_DEFAULT}:1::::::\nold:{SHA512_DEFAULT}:1::::::\n"
        f"owner:{YESCRYPT_OTHER}:1::::::\nlocked:!{YESCRYPT_DEFAULT}:1::::::\n"
    )
    commands: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        commands.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(system_access, "SHADOW_PATH", shadow)
    monkeypatch.setattr(system_access.subprocess, "run", fake_run)
    assert system_access.lock_public_default_logins() == ["pi", "old"]
    assert commands == [["usermod", "--lock", "pi"], ["usermod", "--lock", "old"]]


def test_nothing_on_the_host_changes_outside_a_pi_install(tmp_path: Path, monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("must not run host commands")

    monkeypatch.setattr(system_access.subprocess, "run", forbidden)
    system_access.prepare_on_startup(ConfigManager(data_dir=tmp_path))
    assert system_access.ssh_status() == {"available": False, "user": "", "password_set": False}


def test_setup_code_file_exists_only_until_setup_is_done(tmp_path: Path, boot: Path):
    mgr = ConfigManager(data_dir=tmp_path / "data")
    mgr.ensure_setup_code()
    system_access.prepare_on_startup(mgr)
    code_file = boot / system_access.SETUP_CODE_FILE
    assert mgr.get_setup_code() in code_file.read_text()

    # The code survives a restart, so the file stays correct.
    again = ConfigManager(data_dir=tmp_path / "data")
    again.ensure_setup_code()
    assert again.get_setup_code() == mgr.get_setup_code()

    mgr.set_admin_password("skyline-42")
    system_access.sync_setup_code_file(mgr)
    assert not code_file.exists()


def test_reset_file_restarts_setup_once(tmp_path: Path, boot: Path):
    mgr = ConfigManager(data_dir=tmp_path / "data")
    mgr.set_admin_password("skyline-42")
    # Windows hides extensions, so the name often ends up doubled.
    (boot / "fpvfeed-reset-admin.txt.txt").touch()

    system_access.prepare_on_startup(mgr)
    assert not mgr.is_admin_password_set()
    assert mgr.get_setup_code() in (boot / system_access.SETUP_CODE_FILE).read_text()
    assert list(boot.glob(system_access.RESET_GLOB)) == []

    mgr.set_admin_password("new-skyline")
    system_access.prepare_on_startup(mgr)
    assert mgr.check_admin_password("new-skyline")
