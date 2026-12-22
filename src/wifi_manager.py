"""Raspberry Pi 4B Wi-Fi mode manager (Hotspot vs. Client Wi-Fi with safe fallback)."""

from __future__ import annotations

import argparse
import logging
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

from .config import ConfigManager, PROJECT_ROOT, detect_local_ip

logger = logging.getLogger(__name__)

HOTSPOT_CON = "fpv-hotspot"
CLIENT_CON = "fpv-client"
SETUP_HOTSPOT_SH = PROJECT_ROOT / "pi" / "setup-hotspot.sh"
HOSTAPD_CONF = "/run/fpvfeed-hostapd.conf"
HOSTAPD_PID = Path("/run/fpvfeed-hostapd.pid")
DNSMASQ_CONF = "/run/fpvfeed-dnsmasq.conf"
DNSMASQ_PID = Path("/run/fpvfeed-dnsmasq.pid")

_SPLIT_UNESCAPED_COLON = re.compile(r"(?<!\\):")


def is_nmcli_available() -> bool:
    """Return True if NetworkManager's nmcli CLI is installed (Raspberry Pi OS Bookworm)."""
    return shutil.which("nmcli") is not None


def _unescape_nmcli(field: str) -> str:
    return field.replace("\\:", ":").replace("\\\\", "\\")


def parse_nmcli_scan_output(stdout: str) -> list[dict[str, Any]]:
    """Parse `nmcli -t -f SSID,SIGNAL,SECURITY dev wifi list` into unique networks."""
    best: dict[str, dict[str, Any]] = {}
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = _SPLIT_UNESCAPED_COLON.split(line)
        if len(parts) < 2:
            continue
        ssid = _unescape_nmcli(parts[0]).strip()
        if not ssid:
            continue
        try:
            signal = int(parts[1])
        except ValueError:
            signal = 0
        security = _unescape_nmcli(":".join(parts[2:])).strip() if len(parts) >= 3 else ""
        if ssid not in best or signal > best[ssid]["signal"]:
            best[ssid] = {"ssid": ssid, "signal": signal, "security": security or "Open"}
    return sorted(best.values(), key=lambda item: item["signal"], reverse=True)


def _dbm_to_percent(dbm: float) -> int:
    # Linear map -90 dBm -> 0%, -30 dBm -> 100%
    return max(0, min(100, int(round((dbm + 90.0) * (100.0 / 60.0)))))


def parse_iw_scan_output(stdout: str) -> list[dict[str, Any]]:
    """Parse `iw dev <iface> scan [ap-force]` output into unique networks sorted by signal."""
    best: dict[str, dict[str, Any]] = {}
    cur_ssid = ""
    cur_sig = 0
    cur_rsn = False
    cur_wpa = False
    cur_privacy = False

    def _flush() -> None:
        if not cur_ssid:
            return
        if cur_rsn and cur_wpa:
            sec = "WPA/WPA2"
        elif cur_rsn:
            sec = "WPA2"
        elif cur_wpa:
            sec = "WPA"
        elif cur_privacy:
            sec = "WEP"
        else:
            sec = "Open"
        if cur_ssid not in best or cur_sig > best[cur_ssid]["signal"]:
            best[cur_ssid] = {"ssid": cur_ssid, "signal": cur_sig, "security": sec}

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if line.startswith("BSS "):
            _flush()
            cur_ssid = ""
            cur_sig = 0
            cur_rsn = False
            cur_wpa = False
            cur_privacy = False
        elif line.startswith("SSID:"):
            cur_ssid = line.split(":", 1)[1].strip()
        elif line.startswith("signal:"):
            m = re.search(r"(-?\d+(?:\.\d+)?)\s*dBm", line)
            if m:
                cur_sig = _dbm_to_percent(float(m.group(1)))
        elif line.startswith("RSN:"):
            cur_rsn = True
        elif line.startswith("WPA:"):
            cur_wpa = True
        elif line.startswith("capability:") and "Privacy" in line:
            cur_privacy = True

    _flush()
    return sorted(best.values(), key=lambda item: item["signal"], reverse=True)


def scan_wifi_networks(iface: str = "wlan0") -> list[dict[str, Any]]:
    """Scan nearby Wi-Fi networks via nmcli, falling back to `iw scan ap-force` when hostapd owns wlan0."""
    if is_nmcli_available():
        try:
            res = subprocess.run(
                ["nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY", "dev", "wifi", "list", "ifname", iface, "--rescan", "yes"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if res.returncode == 0:
                nets = parse_nmcli_scan_output(res.stdout)
                if nets:
                    return nets
        except Exception as exc:
            logger.warning("nmcli Wi-Fi scan failed: %s", exc)

    if shutil.which("iw") is not None:
        for cmd in (["iw", "dev", iface, "scan", "ap-force"], ["iw", "dev", iface, "scan"]):
            try:
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
                if res.returncode == 0:
                    nets = parse_iw_scan_output(res.stdout)
                    if nets:
                        return nets
            except Exception as exc:
                logger.warning("iw Wi-Fi scan failed (%s): %s", " ".join(cmd), exc)

    return []


def _get_connected_ssid(iface: str = "wlan0") -> str:
    if not is_nmcli_available():
        return ""
    try:
        res = subprocess.run(
            ["nmcli", "-t", "-f", "ACTIVE,SSID,DEVICE", "dev", "wifi"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        for line in res.stdout.splitlines():
            parts = _SPLIT_UNESCAPED_COLON.split(line.strip())
            if len(parts) >= 3 and parts[0] == "yes" and parts[2] == iface:
                return _unescape_nmcli(parts[1])
    except Exception:
        pass
    return ""


def _is_hostapd_running() -> bool:
    if not HOSTAPD_PID.exists():
        return False
    try:
        pid = int(HOSTAPD_PID.read_text(encoding="utf-8").strip())
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _stop_hotspot_daemons(iface: str = "wlan0") -> None:
    for pid_path in (HOSTAPD_PID, DNSMASQ_PID):
        if pid_path.exists():
            try:
                pid = int(pid_path.read_text(encoding="utf-8").strip())
                os.kill(pid, signal.SIGTERM)
            except Exception:
                pass
            try:
                pid_path.unlink()
            except OSError:
                pass
    subprocess.run(["pkill", "-f", HOSTAPD_CONF], capture_output=True, check=False)
    subprocess.run(["pkill", "-f", DNSMASQ_CONF], capture_output=True, check=False)
    subprocess.run(["ip", "addr", "flush", "dev", iface], capture_output=True, check=False)


def get_wifi_status(cfg: dict[str, Any], iface: str = "wlan0") -> dict[str, Any]:
    """Return current Wi-Fi status for the Admin UI."""
    net = cfg.get("network", {})
    hs = cfg.get("hotspot", {})
    connected = _get_connected_ssid(iface)
    if not connected and _is_hostapd_running():
        connected = f"{hs.get('ssid', 'FPV-Live')} (Hotspot)"
    return {
        "nmcli_available": is_nmcli_available(),
        "configured_mode": net.get("mode", "hotspot"),
        "client_ssid": net.get("client_ssid", ""),
        "fallback_to_hotspot": bool(net.get("fallback_to_hotspot", True)),
        "connected_ssid": connected,
        "hostapd_running": _is_hostapd_running(),
        "ip": detect_local_ip(),
        "iface": iface,
    }


def _start_hotspot(cfg: dict[str, Any], iface: str = "wlan0") -> dict[str, Any]:
    hs = cfg.get("hotspot", {})
    ssid = str(hs.get("ssid", "FPV-Live"))
    password = str(hs.get("password", "fpv12345"))
    ip = str(hs.get("ip", "10.42.0.1"))
    band = str(hs.get("band", "2.4ghz"))
    env = {
        **os.environ,
        "FPV_SSID": ssid,
        "FPV_PASS": password,
        "FPV_IP_CIDR": f"{ip}/24",
        "FPV_BAND": band,
    }
    subprocess.run(["nmcli", "connection", "down", CLIENT_CON], capture_output=True, check=False)
    res = subprocess.run(
        ["bash", str(SETUP_HOTSPOT_SH), iface],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout).strip()
        logger.error("Failed to start hotspot: %s", err)
        return {
            "ok": False,
            "applied_live": True,
            "active_mode": "hotspot",
            "message": f"Hotspot setup failed: {err}",
        }
    return {
        "ok": True,
        "applied_live": True,
        "active_mode": "hotspot",
        "ip": ip,
        "message": f"Hotspot '{ssid}' is active at http://{ip}/",
    }


def apply_network_mode(cfg: dict[str, Any], iface: str = "wlan0") -> dict[str, Any]:
    """Apply configured Wi-Fi mode ('hotspot' or 'client') on the Raspberry Pi."""
    net = cfg.get("network", {})
    mode = str(net.get("mode", "hotspot"))
    if not is_nmcli_available():
        return {
            "ok": True,
            "applied_live": False,
            "active_mode": mode,
            "message": "Saved. Live Wi-Fi switching runs on the Raspberry Pi 4B.",
        }

    if mode != "client":
        return _start_hotspot(cfg, iface=iface)

    client_ssid = str(net.get("client_ssid", "")).strip()
    client_password = str(net.get("client_password", ""))
    fallback = bool(net.get("fallback_to_hotspot", True))

    if not client_ssid:
        if fallback:
            res = _start_hotspot(cfg, iface=iface)
            res["fell_back"] = True
            res["message"] = "No client Wi-Fi SSID configured; running hotspot."
            return res
        return {
            "ok": False,
            "applied_live": True,
            "active_mode": "client",
            "message": "Client Wi-Fi SSID is empty.",
        }

    # Stop hostapd/dnsmasq and hand wlan0 back to NetworkManager cleanly.
    _stop_hotspot_daemons(iface)
    subprocess.run(["nmcli", "connection", "down", HOTSPOT_CON], capture_output=True, check=False)
    subprocess.run(["nmcli", "dev", "set", iface, "managed", "yes"], capture_output=True, check=False)
    for _ in range(10):
        res = subprocess.run(
            ["nmcli", "-t", "-f", "DEVICE,STATE", "dev"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        state = ""
        for line in res.stdout.splitlines():
            parts = line.strip().split(":", 1)
            if len(parts) == 2 and parts[0] == iface:
                state = parts[1]
                break
        if state and state not in {"unmanaged", "unavailable"}:
            break
        time.sleep(0.5)
    subprocess.run(["nmcli", "connection", "delete", CLIENT_CON], capture_output=True, check=False)
    subprocess.run(["nmcli", "dev", "wifi", "rescan", "ifname", iface], capture_output=True, check=False)
    time.sleep(2.0)

    connect_cmd = [
        "nmcli", "--wait", "25", "dev", "wifi", "connect", client_ssid,
        "ifname", iface,
        "name", CLIENT_CON,
    ]
    if client_password:
        connect_cmd += ["password", client_password]

    up_res = subprocess.run(
        connect_cmd,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if up_res.returncode == 0:
        ip = detect_local_ip()
        return {
            "ok": True,
            "applied_live": True,
            "active_mode": "client",
            "ip": ip,
            "message": f"Joined '{client_ssid}' at {ip}.",
        }
    err = (up_res.stderr or up_res.stdout).strip()

    logger.warning("Could not join Wi-Fi '%s': %s", client_ssid, err)
    if fallback:
        fb = _start_hotspot(cfg, iface=iface)
        fb["ok"] = False
        fb["fell_back"] = True
        fb["message"] = f"Could not join '{client_ssid}'; fell back to hotspot."
        return fb

    return {
        "ok": False,
        "applied_live": True,
        "active_mode": "client",
        "fell_back": False,
        "message": f"Could not join '{client_ssid}': {err}",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="FPVFeedShare Wi-Fi mode manager")
    parser.add_argument("--apply-boot", action="store_true", help="Apply configured Wi-Fi mode on boot")
    parser.add_argument("--iface", default="wlan0", help="Wireless interface (default: wlan0)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    if args.apply_boot:
        cfg = ConfigManager().get()
        result = apply_network_mode(cfg, iface=args.iface)
        logger.info("Boot Wi-Fi apply result: %s", result)


if __name__ == "__main__":
    main()
