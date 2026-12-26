"""Thread-safe configuration manager and asset path helpers."""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import socket
import threading
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.default.json"

VALID_INPUT_MODES = {"auto", "usb", "rtsp"}
VALID_PRESETS = {"friends", "gathering"}
VALID_POSITIONS = {"top-left", "top-right", "bottom-left", "bottom-right"}
VALID_FRAME_STYLES = {"none", "corners", "racing", "cinema", "custom"}
VALID_BANDS = {"5ghz", "2.4ghz"}
VALID_NETWORK_MODES = {"hotspot", "client"}
VALID_USB_MBPS = {10, 15, 20, 30, 40, 50}
MEDIAMTX_PORTS = {
    "mediamtx_rtsp_port": 8554,
    "mediamtx_webrtc_port": 8889,
    "mediamtx_hls_port": 8888,
    "mediamtx_api_port": 9997,
}
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SETUP_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # No 0/O or 1/I/L: people type it by hand.


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Return a deep copy of base merged with keys from override."""
    result = copy.deepcopy(base)
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = deep_merge(result[key], value)
        elif key in result and isinstance(result[key], dict):
            continue  # A section can only be replaced by another section, never by null or a plain value.
        else:
            result[key] = copy.deepcopy(value)
    return result


def detect_local_ip() -> str:
    """Return this machine's primary LAN IPv4 address (best-effort)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                return ip
    except OSError:
        pass
    return "127.0.0.1"


def _is_local_ip(ip: str) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.bind((ip, 0))
            return True
    except OSError:
        return False


def resolve_viewer_ip(configured_ip: str) -> str:
    """Resolve the reachable viewer IP: use Pi hotspot IP when bound locally, else LAN IP."""
    ip = (configured_ip or "").strip()
    if not ip or ip.lower() == "auto":
        return detect_local_ip()
    if ip == "10.42.0.1" and not _is_local_ip("10.42.0.1"):
        return detect_local_ip()
    return ip


def is_safe_filename(name: str) -> bool:
    """Validate that an asset filename cannot escape its directory."""
    if not name or "/" in name or "\\" in name or ".." in name:
        return False
    return bool(_SAFE_FILENAME_RE.match(name))


def hash_admin_password(password: str, salt_hex: str | None = None) -> tuple[str, str]:
    """Hash an admin password with PBKDF2-HMAC-SHA256 and a random salt."""
    salt = salt_hex if salt_hex else secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8", errors="replace"),  # same clean-up as _json_safe
        bytes.fromhex(salt),
        120_000,
    ).hex()
    return digest, salt


def verify_admin_password(password: str, hash_hex: str, salt_hex: str) -> bool:
    """Constant-time verification of an admin password against stored PBKDF2 hash."""
    if not hash_hex or not salt_hex:
        return False
    try:
        computed, _ = hash_admin_password(password, salt_hex=salt_hex)
    except ValueError:
        return False
    return hmac.compare_digest(computed, hash_hex)


def _json_safe(value: Any) -> Any:
    """Deep-copy a JSON value, dropping NaN/Infinity and broken Unicode that cannot be sent back to browsers."""
    if isinstance(value, dict):
        return {_json_safe(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    if isinstance(value, str):
        return value.encode("utf-8", errors="replace").decode("utf-8")
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _safe_port(value: Any, default: int) -> int:
    port = _safe_int(value, default)
    return port if 1 <= port <= 65535 else default


def generate_setup_code() -> str:
    """Return a random one-time code such as 'K7QM-3XWD'."""
    chars = "".join(secrets.choice(_SETUP_CODE_ALPHABET) for _ in range(8))
    return f"{chars[:4]}-{chars[4:]}"


def _safe_int(value: Any, default: int) -> int:
    """Safely coerce a numeric value or string to int, returning default on invalid/empty input."""
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def validate_and_clamp_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Validate user-editable fields and normalize unsafe/out-of-range values."""
    out = _json_safe(cfg)

    hotspot = out.setdefault("hotspot", {})
    hotspot["ssid"] = str(hotspot.get("ssid", "FPV-Live")).strip()[:32] or "FPV-Live"
    hotspot["password"] = str(hotspot.get("password", "fpv12345"))[:63]
    hotspot["ip"] = str(hotspot.get("ip", "10.42.0.1")).strip() or "10.42.0.1"
    if hotspot.get("band") not in VALID_BANDS:
        hotspot["band"] = "2.4ghz"
    port = _safe_int(hotspot.get("viewer_port", 8080), 8080)
    hotspot["viewer_port"] = max(80, min(65535, port))

    network = out.setdefault("network", {})
    if network.get("mode") not in VALID_NETWORK_MODES:
        network["mode"] = "hotspot"
    network["client_ssid"] = str(network.get("client_ssid", "")).strip()[:32]
    network["client_password"] = str(network.get("client_password", ""))[:63]
    network["fallback_to_hotspot"] = bool(network.get("fallback_to_hotspot", True))

    inp = out.setdefault("input", {})
    if inp.get("mode") not in VALID_INPUT_MODES:
        inp["mode"] = "auto"
    inp["rtsp_url"] = str(inp.get("rtsp_url", "")).strip()
    mbps = _safe_int(inp.get("usb_bitrate_mbps", 20), 20)
    if mbps not in VALID_USB_MBPS:
        mbps = min(VALID_USB_MBPS, key=lambda x: abs(x - mbps))
    inp["usb_bitrate_mbps"] = mbps
    inp["usb_osd"] = bool(inp.get("usb_osd", True))
    inp["usb_screen_share"] = bool(inp.get("usb_screen_share", False))

    stream = out.setdefault("stream", {})
    if stream.get("preset") not in VALID_PRESETS:
        stream["preset"] = "friends"
    stream["gathering_bitrate_kbps"] = max(500, min(12000, _safe_int(stream.get("gathering_bitrate_kbps", 2200), 2200)))
    stream["gathering_fps"] = max(15, min(60, _safe_int(stream.get("gathering_fps", 30), 30)))
    stream["gathering_height"] = max(360, min(1080, _safe_int(stream.get("gathering_height", 720), 720)))
    stream["demo_mode"] = bool(stream.get("demo_mode", False))
    for key, default_port in MEDIAMTX_PORTS.items():
        stream[key] = _safe_port(stream.get(key), default_port)

    hdmi = out.setdefault("hdmi", {})
    hdmi["show_qr"] = bool(hdmi.get("show_qr", True))
    if hdmi.get("qr_position") not in VALID_POSITIONS:
        hdmi["qr_position"] = "bottom-right"
    hdmi["show_status_badge"] = bool(hdmi.get("show_status_badge", True))

    ov = out.setdefault("overlay", {})
    ov["enabled"] = bool(ov.get("enabled", True))
    ov["pilot_name"] = str(ov.get("pilot_name", "")).strip()[:48]
    ov["subtitle"] = str(ov.get("subtitle", "")).strip()[:64]
    logo_fn = str(ov.get("logo_filename", "")).strip()
    ov["logo_filename"] = logo_fn if is_safe_filename(logo_fn) else ""
    if ov.get("logo_position") not in VALID_POSITIONS:
        ov["logo_position"] = "top-left"
    ov["logo_size_px"] = max(32, min(280, _safe_int(ov.get("logo_size_px", 96), 96)))
    if ov.get("frame_style") not in VALID_FRAME_STYLES:
        ov["frame_style"] = "corners"
    frame_fn = str(ov.get("frame_filename", "")).strip()
    ov["frame_filename"] = frame_fn if is_safe_filename(frame_fn) else ""
    color = str(ov.get("accent_color", "#00e5ff")).strip()
    ov["accent_color"] = color if _HEX_COLOR_RE.match(color) else "#00e5ff"
    ov["burn_in_rtsp"] = bool(ov.get("burn_in_rtsp", False))

    admin = out.setdefault("admin", {})
    admin["password_hash"] = str(admin.get("password_hash", "")).strip()
    admin["password_salt"] = str(admin.get("password_salt", "")).strip()

    return out


class ConfigManager:
    """Loads, deep-merges, validates, and persists runtime configuration."""

    def __init__(
        self,
        data_dir: str | Path | None = None,
        default_config_path: str | Path = DEFAULT_CONFIG_PATH,
    ) -> None:
        self._lock = threading.RLock()
        self.default_config_path = Path(default_config_path)
        env_data = os.environ.get("FPVFEED_DATA_DIR")
        self.data_dir = Path(data_dir) if data_dir is not None else (Path(env_data) if env_data else PROJECT_ROOT / "data")
        self.config_path = self.data_dir / "config.json"
        self.assets_dir = self.data_dir / "assets"
        self.assets_dir.mkdir(parents=True, exist_ok=True)
        self._defaults = self._load_json(self.default_config_path)
        self._config = self._load_current()

    @staticmethod
    def _load_json(path: Path) -> dict[str, Any]:
        if not path.exists():
            return {}
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}

    def _load_current(self) -> dict[str, Any]:
        stored: dict[str, Any] = {}
        if self.config_path.exists():
            try:
                stored = self._load_json(self.config_path)
            except (OSError, json.JSONDecodeError):
                stored = {}
        return validate_and_clamp_config(deep_merge(self._defaults, stored))

    def _persist_locked(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = self.config_path.with_suffix(".json.tmp")
        with tmp_path.open("w", encoding="utf-8") as fh:
            json.dump(self._config, fh, indent=2)
            fh.write("\n")
        tmp_path.replace(self.config_path)

    def get(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._config)

    def default_hotspot(self) -> dict[str, Any]:
        """Return the shipped hotspot settings, before any saved changes."""
        return validate_and_clamp_config(self._defaults)["hotspot"]

    def get_public(self) -> dict[str, Any]:
        """Return config safe for API/SSE clients without exposing password hash/salt."""
        with self._lock:
            out = copy.deepcopy(self._config)
            pw_hash = out.get("admin", {}).get("password_hash", "")
            out["admin"] = {"password_set": bool(pw_hash)}
            hs = out.setdefault("hotspot", {})
            net = out.setdefault("network", {})
            hotspot_ip = str(hs.get("ip", "10.42.0.1")).strip() or "10.42.0.1"
            raw_client_pw = str(net.get("client_password", ""))
            net["client_password"] = ""
            net["client_password_set"] = bool(raw_client_pw)

            if net.get("mode") == "client":
                if _is_local_ip(hotspot_ip):
                    # Pi fell back to its own hotspot while configured for client mode.
                    hs["effective_ip"] = hotspot_ip
                    net["show_wifi_qr"] = True
                    net["active_wifi_ssid"] = str(hs.get("ssid", "FPV-Live"))
                    net["active_wifi_password"] = str(hs.get("password", ""))
                    net["fell_back"] = True
                else:
                    hs["effective_ip"] = detect_local_ip()
                    net["show_wifi_qr"] = False
                    net["active_wifi_ssid"] = ""
                    net["active_wifi_password"] = ""
                    net["fell_back"] = False
            else:
                hs["effective_ip"] = resolve_viewer_ip(hotspot_ip)
                net["show_wifi_qr"] = True
                net["active_wifi_ssid"] = str(hs.get("ssid", "FPV-Live"))
                net["active_wifi_password"] = str(hs.get("password", ""))
                net["fell_back"] = False

            hs["qr_ready"] = bool(
                hs["effective_ip"]
                and hs["effective_ip"] != "127.0.0.1"
                and (not net["show_wifi_qr"] or net["active_wifi_ssid"])
            )
            return out

    def is_admin_password_set(self) -> bool:
        with self._lock:
            admin = self._config.get("admin", {})
            return bool(admin.get("password_hash") and admin.get("password_salt"))

    def check_admin_password(self, password: str) -> bool:
        with self._lock:
            admin = self._config.get("admin", {})
            return verify_admin_password(
                password,
                str(admin.get("password_hash", "")),
                str(admin.get("password_salt", "")),
            )

    def set_admin_password(self, new_password: str) -> None:
        """Set a new admin password. This also ends first-time setup and discards its code."""
        if not new_password:
            raise ValueError("Admin password must not be empty")
        with self._lock:
            pw_hash, pw_salt = hash_admin_password(new_password)
            self._config["admin"] = {"password_hash": pw_hash, "password_salt": pw_salt}
            self._persist_locked()

    def ensure_setup_code(self) -> None:
        """Create the one-time setup code if there is no admin password and no code yet."""
        with self._lock:
            if self.is_admin_password_set() or self._config["admin"].get("setup_code"):
                return
            self._config["admin"]["setup_code"] = generate_setup_code()
            self._persist_locked()

    def get_setup_code(self) -> str:
        """Return the setup code, or '' once an admin password is set."""
        with self._lock:
            if self.is_admin_password_set():
                return ""
            return str(self._config.get("admin", {}).get("setup_code", ""))

    def check_setup_code(self, code: str) -> bool:
        expected = self.get_setup_code().replace("-", "")
        given = re.sub(r"[\s-]", "", code).upper()
        return bool(expected) and hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))

    def reset_admin_password(self) -> None:
        """Forget the admin password and start first-time setup again with a new code."""
        with self._lock:
            self._config["admin"] = {"password_hash": "", "password_salt": ""}
            self.ensure_setup_code()

    def update(self, patch: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Deep-merge patch (ignoring 'admin'), persist to disk, and return (public_config, ingest_changed)."""
        with self._lock:
            old = self._config
            safe_patch = {k: v for k, v in patch.items() if k != "admin"}
            if isinstance(safe_patch.get("network"), dict):
                net_patch = copy.deepcopy(safe_patch["network"])
                if "client_password" in net_patch and (net_patch["client_password"] is None or net_patch["client_password"] == ""):
                    net_patch.pop("client_password", None)
                net_patch.pop("client_password_set", None)
                net_patch.pop("show_wifi_qr", None)
                net_patch.pop("active_wifi_ssid", None)
                net_patch.pop("active_wifi_password", None)
                net_patch.pop("fell_back", None)
                safe_patch["network"] = net_patch
            merged = validate_and_clamp_config(deep_merge(old, safe_patch))
            merged["admin"] = copy.deepcopy(old.get("admin", {"password_hash": "", "password_salt": ""}))
            ingest_changed = (
                old.get("input") != merged.get("input")
                or old.get("stream") != merged.get("stream")
                or old.get("overlay", {}).get("burn_in_rtsp") != merged.get("overlay", {}).get("burn_in_rtsp")
                or (
                    merged.get("overlay", {}).get("burn_in_rtsp")
                    and (
                        old.get("overlay", {}).get("logo_filename") != merged.get("overlay", {}).get("logo_filename")
                        or old.get("overlay", {}).get("frame_filename") != merged.get("overlay", {}).get("frame_filename")
                    )
                )
            )
            self._config = merged
            self._persist_locked()
            return self.get_public(), ingest_changed

    def asset_path(self, filename: str) -> Path | None:
        if not is_safe_filename(filename):
            return None
        path = (self.assets_dir / filename).resolve()
        if path.parent != self.assets_dir.resolve():
            return None
        return path
