"""Save the installer's FPV_SSID / FPV_PASS into the persistent config.

Run by pi/install.sh. Only values still at their shipped default are replaced, so re-running
the installer never undoes a name or password chosen in the admin page. Prints the resulting
hotspot name and password on two lines for the installer to use.
"""

from __future__ import annotations

import os
import sys

from .config import ConfigManager


def validate_hotspot_values(ssid: str, password: str) -> None:
    """Raise ValueError if a non-empty value would be altered on save or rejected by hostapd."""
    if ssid and (len(ssid.encode("utf-8", "replace")) > 32 or not ssid.isprintable()):
        raise ValueError("FPV_SSID must be at most 32 bytes with no control characters.")
    if password and not (8 <= len(password) <= 63 and password.isascii() and password.isprintable()):
        raise ValueError("FPV_PASS must be 8 to 63 plain ASCII characters.")


def seed_hotspot(mgr: ConfigManager, ssid: str = "", password: str = "") -> list[str]:
    """Persist the given values where the config still holds the default; return the fields kept."""
    ssid = ssid.strip()
    validate_hotspot_values(ssid, password)
    current = mgr.get()["hotspot"]
    patch: dict[str, str] = {}
    kept: list[str] = []
    for key, value in (("ssid", ssid), ("password", password)):
        if not value or value == current[key]:
            continue
        if current[key] == mgr.default_hotspot()[key]:
            patch[key] = value
        else:
            kept.append(key)
    if patch:
        mgr.update({"hotspot": patch})
    return kept


def main() -> int:
    mgr = ConfigManager()
    try:
        kept = seed_hotspot(mgr, os.environ.get("FPV_SSID", ""), os.environ.get("FPV_PASS", ""))
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    for key in kept:
        label = "name" if key == "ssid" else "password"
        print(f"Keeping the saved hotspot {label}; change it in the admin page.", file=sys.stderr)
    hotspot = mgr.get()["hotspot"]
    print(hotspot["ssid"])
    print(hotspot["password"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
