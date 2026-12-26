"""Host-level access on the Pi: SSH password, and the setup code / reset files on the boot partition.

Everything here is a no-op unless the server runs as root from /opt/fpvfeedshare, so a
development machine is never modified.
"""

from __future__ import annotations

import ctypes
import hmac
import logging
import os
import subprocess
from pathlib import Path
from typing import Any

from .config import PROJECT_ROOT, ConfigManager

logger = logging.getLogger("fpvfeedshare.access")

INSTALL_DIR = Path("/opt/fpvfeedshare")
SHADOW_PATH = Path("/etc/shadow")
BOOT_DIRS = (Path("/boot/firmware"), Path("/boot"))
SETUP_CODE_FILE = "fpvfeed-setup-code.txt"
RESET_GLOB = "fpvfeed-reset-admin*"

# Published in the README and older images, so it must never open an SSH login.
PUBLIC_DEFAULT_PASSWORD = "fpv12345"


def is_managed_pi() -> bool:
    return os.name == "posix" and os.geteuid() == 0 and PROJECT_ROOT == INSTALL_DIR.resolve()


# ---------------------------------------------------------------------- SSH password


def _password_hashes() -> dict[str, str]:
    """Return {user: hash} for accounts that have a usable (not locked or empty) password."""
    hashes: dict[str, str] = {}
    for line in SHADOW_PATH.read_text(encoding="utf-8").splitlines():
        fields = line.split(":")
        if len(fields) > 1 and fields[1].startswith("$"):
            hashes[fields[0]] = fields[1]
    return hashes


def _matches_hash(password: str, hashed: str) -> bool:
    # Python's crypt module is gone in 3.13, and hashlib has no yescrypt (the Debian default).
    lib = ctypes.CDLL("libcrypt.so.1")
    lib.crypt.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
    lib.crypt.restype = ctypes.c_char_p
    computed = lib.crypt(password.encode("utf-8"), hashed.encode("utf-8"))
    return bool(computed) and hmac.compare_digest(computed, hashed.encode("utf-8"))


def lock_public_default_logins() -> list[str]:
    """Lock the password of every account still using the public default. SSH keys keep working."""
    locked: list[str] = []
    for user, hashed in _password_hashes().items():
        if _matches_hash(PUBLIC_DEFAULT_PASSWORD, hashed):
            subprocess.run(["usermod", "--lock", user], check=True, capture_output=True, text=True)
            locked.append(user)
    return locked


def login_user() -> str | None:
    """The account the installer or image set up: owner of the install folder, else 'pi'."""
    import pwd  # POSIX only

    try:
        entry = pwd.getpwuid(INSTALL_DIR.stat().st_uid)
        if entry.pw_uid >= 1000:
            return entry.pw_name
        return pwd.getpwnam("pi").pw_name
    except (KeyError, OSError):
        return None


def ssh_status() -> dict[str, Any]:
    user = login_user() if is_managed_pi() else None
    if not user:
        return {"available": False, "user": "", "password_set": False}
    return {"available": True, "user": user, "password_set": user in _password_hashes()}


def set_ssh_password(user: str, password: str) -> None:
    subprocess.run(
        ["chpasswd"],
        input=f"{user}:{password}\n",
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


# ---------------------------------------------------------------------- Boot partition files


def _boot_dir() -> Path | None:
    """The FAT partition that any computer can read when the microSD card is inserted."""
    if not is_managed_pi():
        return None
    return next((d for d in BOOT_DIRS if (d / "config.txt").is_file()), None)


def _apply_reset_request(boot: Path, cfg_mgr: ConfigManager) -> None:
    requests = [p for p in boot.glob(RESET_GLOB) if p.is_file()]
    if not requests:
        return
    # Delete first: if that fails, a reset would repeat on every boot.
    for path in requests:
        path.unlink()
    cfg_mgr.reset_admin_password()
    logger.warning("Admin password was reset by a file on the boot partition")


def sync_setup_code_file(cfg_mgr: ConfigManager) -> None:
    """Keep the setup code readable on the microSD card until an admin password is set."""
    boot = _boot_dir()
    if boot is None:
        return
    path = boot / SETUP_CODE_FILE
    code = cfg_mgr.get_setup_code()
    try:
        if not code:
            path.unlink(missing_ok=True)
            return
        text = (
            f"FPVFeedShare setup code: {code}\r\n"
            "Open /admin on the Pi (http://10.42.0.1:8080/admin on its hotspot),\r\n"
            "enter this code and choose an admin password.\r\n"
        )
        if path.is_file() and path.read_bytes() == text.encode("ascii"):
            return
        with path.open("wb") as fh:
            fh.write(text.encode("ascii"))
            fh.flush()
            os.fsync(fh.fileno())  # Headless owners pull the power to read the card.
    except OSError as exc:
        logger.error("Could not update %s: %s", path, exc)


def prepare_on_startup(cfg_mgr: ConfigManager) -> None:
    """Run once when the server starts. Failures are logged so the stream still comes up."""
    boot = _boot_dir()
    if boot is not None:
        try:
            _apply_reset_request(boot, cfg_mgr)
        except OSError as exc:
            logger.error("Could not apply the admin password reset: %s", exc)
    sync_setup_code_file(cfg_mgr)

    code = cfg_mgr.get_setup_code()
    if code:
        logger.warning("No admin password yet. Open /admin and enter setup code %s", code)

    if is_managed_pi():
        try:
            for user in lock_public_default_logins():
                logger.warning(
                    "Turned off the public default SSH password for '%s'. Set a new one in /admin.", user
                )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.error("Could not check for the public default SSH password: %s", exc)
