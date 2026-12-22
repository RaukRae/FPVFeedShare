"""Tests for QR generation, config persistence, and RTSP discovery helpers."""

from __future__ import annotations

from pathlib import Path

from src.config import ConfigManager, is_safe_filename
from src.qr_gen import generate_qr_png_bytes, generate_qr_svg, viewer_url, wifi_qr_payload
from src.rtsp_discovery import discover_rtsp_candidates, normalize_rtsp_url
from src.wifi_manager import parse_iw_scan_output, parse_nmcli_scan_output


def test_wifi_qr_escaping_and_nopass():
    assert wifi_qr_payload("My;Net:1", "p\\a,s\"s;") == r"WIFI:T:WPA;S:My\;Net\:1;P:p\\a\,s\"s\;;;"
    assert wifi_qr_payload("OpenFPV", "") == "WIFI:T:nopass;S:OpenFPV;;"


def test_qr_svg_and_png_generation():
    svg = generate_qr_svg(viewer_url("10.42.0.1", 8080))
    assert "<svg" in svg
    assert "<path" in svg
    assert viewer_url("10.42.0.1", 80) == "http://10.42.0.1/"

    png = generate_qr_png_bytes("WIFI:T:WPA;S:FPV-Live;P:fpv12345;;")
    assert png.startswith(b"\x89PNG\r\n\x1a\n")


def test_config_manager_merge_validate_and_persist(tmp_path: Path):
    mgr = ConfigManager(data_dir=tmp_path)
    cfg = mgr.get()
    assert cfg["hotspot"]["ssid"] == "FPV-Live"
    assert cfg["stream"]["preset"] == "friends"

    updated, ingest_changed = mgr.update({"overlay": {"pilot_name": "SkyAce", "accent_color": "invalid"}})
    assert ingest_changed is False
    assert updated["overlay"]["pilot_name"] == "SkyAce"
    assert updated["overlay"]["accent_color"] == "#00e5ff"

    updated2, ingest_changed2 = mgr.update({"stream": {"preset": "gathering"}})
    assert ingest_changed2 is True
    assert updated2["stream"]["preset"] == "gathering"

    # Reload from disk
    mgr2 = ConfigManager(data_dir=tmp_path)
    assert mgr2.get()["overlay"]["pilot_name"] == "SkyAce"
    assert mgr2.get()["stream"]["preset"] == "gathering"

    # Invalid / empty numeric fields never raise 500
    mgr2.update({
        "hotspot": {"viewer_port": ""},
        "input": {"usb_bitrate_mbps": None},
        "stream": {"gathering_bitrate_kbps": "bad", "gathering_fps": None, "gathering_height": ""},
        "overlay": {"logo_size_px": "NaN"},
    })
    safe_cfg = mgr2.get()
    assert safe_cfg["hotspot"]["viewer_port"] == 8080
    assert safe_cfg["input"]["usb_bitrate_mbps"] == 20
    assert safe_cfg["stream"]["gathering_bitrate_kbps"] == 2200
    assert safe_cfg["stream"]["gathering_fps"] == 30
    assert safe_cfg["stream"]["gathering_height"] == 720
    assert safe_cfg["overlay"]["logo_size_px"] == 96


def test_safe_filename_and_rtsp_leases(tmp_path: Path):
    assert is_safe_filename("logo_123.png") is True
    assert is_safe_filename("../evil.png") is False
    assert is_safe_filename("a/b.png") is False

    assert normalize_rtsp_url("rtsp//:192.168.1.193:8554/live") == "rtsp://192.168.1.193:8554/live"
    assert normalize_rtsp_url("192.168.1.193") == "rtsp://192.168.1.193:8554/live"
    assert normalize_rtsp_url("192.168.1.193:8554") == "rtsp://192.168.1.193:8554/live"
    assert normalize_rtsp_url("rtsp://10.42.0.99/live") == "rtsp://10.42.0.99:8554/live"

    lease_file = tmp_path / "dnsmasq.leases"
    lease_file.write_text(
        "1700000000 aa:bb:cc:dd:ee:01 10.42.0.25 dji-goggles *\n"
        "1700000000 aa:bb:cc:dd:ee:02 10.42.0.1 self *\n",
        encoding="utf-8",
    )
    candidates = discover_rtsp_candidates(
        configured_url="rtsp://10.42.0.99:8554/live",
        self_ip="10.42.0.1",
        lease_files=[str(lease_file)],
    )
    assert candidates[0] == "rtsp://10.42.0.99:8554/live"
    assert "rtsp://10.42.0.25:8554/live" in candidates
    assert "rtsp://10.42.0.25/live" in candidates
    assert candidates.index("rtsp://10.42.0.25:8554/live") < candidates.index("rtsp://10.42.0.25/live")
    assert "rtsp://10.42.0.1/live" not in candidates
    assert "rtsp://10.42.0.1:8554/live" not in candidates


def test_wifi_scan_parser_and_network_mode_config(tmp_path: Path):
    sample = (
        "VenueWiFi:45:WPA2\n"
        "VenueWiFi:82:WPA2\n"
        ":90:WPA2\n"
        "Cafe\\:Free:60:\n"
        "HomeNet:70:WPA2 WPA3\n"
    )
    nets = parse_nmcli_scan_output(sample)
    assert [n["ssid"] for n in nets] == ["VenueWiFi", "HomeNet", "Cafe:Free"]
    assert nets[0]["signal"] == 82
    assert nets[2]["security"] == "Open"

    mgr = ConfigManager(data_dir=tmp_path)
    pub_hs = mgr.get_public()
    assert pub_hs["network"]["mode"] == "hotspot"
    assert pub_hs["network"]["show_wifi_qr"] is True
    assert pub_hs["network"]["active_wifi_ssid"] == "FPV-Live"

    mgr.update({
        "network": {
            "mode": "client",
            "client_ssid": "ClubWiFi",
            "client_password": "secret",
            "fallback_to_hotspot": True,
        }
    })
    pub_client = mgr.get_public()
    assert pub_client["network"]["mode"] == "client"
    assert pub_client["network"]["client_password"] == ""
    assert pub_client["network"]["client_password_set"] is True
    # Note: on machines where 10.42.0.1 isn't bound locally, show_wifi_qr is False
    if not pub_client["network"]["fell_back"]:
        assert pub_client["network"]["show_wifi_qr"] is False
        assert pub_client["network"]["active_wifi_ssid"] == ""
        assert pub_client["network"]["active_wifi_password"] == ""

    # Blank password update keeps existing stored password
    mgr.update({"network": {"client_password": ""}})
    assert mgr.get()["network"]["client_password"] == "secret"

    # Invalid mode falls back to hotspot
    mgr.update({"network": {"mode": "bogus"}})
    assert mgr.get()["network"]["mode"] == "hotspot"


def test_qr_ready_and_client_fallback_detection(tmp_path: Path, monkeypatch):
    import src.config as cfg_mod

    mgr = ConfigManager(data_dir=tmp_path)
    mgr.update({
        "network": {
            "mode": "client",
            "client_ssid": "ClubWiFi",
            "client_password": "secret",
            "fallback_to_hotspot": True,
        }
    })

    # No DHCP IP yet -> qr_ready is False, Wi-Fi QR hidden, password never exposed
    monkeypatch.setattr(cfg_mod, "_is_local_ip", lambda _ip: False)
    monkeypatch.setattr(cfg_mod, "detect_local_ip", lambda: "127.0.0.1")
    pub_wait = mgr.get_public()
    assert pub_wait["hotspot"]["qr_ready"] is False
    assert pub_wait["network"]["fell_back"] is False
    assert pub_wait["network"]["show_wifi_qr"] is False
    assert pub_wait["network"]["client_password"] == ""
    assert pub_wait["network"]["client_password_set"] is True

    # DHCP IP assigned -> viewer QR ready, Wi-Fi QR still hidden in client mode
    monkeypatch.setattr(cfg_mod, "detect_local_ip", lambda: "192.168.10.44")
    pub_client = mgr.get_public()
    assert pub_client["hotspot"]["qr_ready"] is True
    assert pub_client["hotspot"]["effective_ip"] == "192.168.10.44"
    assert pub_client["network"]["show_wifi_qr"] is False
    assert pub_client["network"]["active_wifi_ssid"] == ""
    assert pub_client["network"]["active_wifi_password"] == ""
    assert pub_client["network"]["fell_back"] is False

    # Hotspot IP is active locally -> Pi fell back to hotspot, Wi-Fi QR shown again
    monkeypatch.setattr(cfg_mod, "_is_local_ip", lambda ip: ip == "10.42.0.1")
    pub_fb = mgr.get_public()
    assert pub_fb["hotspot"]["qr_ready"] is True
    assert pub_fb["hotspot"]["effective_ip"] == "10.42.0.1"
    assert pub_fb["network"]["show_wifi_qr"] is True
    assert pub_fb["network"]["active_wifi_ssid"] == "FPV-Live"
    assert pub_fb["network"]["fell_back"] is True


def test_iw_scan_parser():
    sample = (
        "BSS aa:bb:cc:dd:ee:01(on wlan0)\n"
        "\tsignal: -72.00 dBm\n"
        "\tcapability: ESS Privacy (0x0411)\n"
        "\tSSID: ClubField\n"
        "\tRSN: * Version: 1\n"
        "BSS aa:bb:cc:dd:ee:02(on wlan0)\n"
        "\tsignal: -48.00 dBm\n"
        "\tcapability: ESS (0x0401)\n"
        "\tSSID: GuestOpen\n"
        "BSS aa:bb:cc:dd:ee:03(on wlan0)\n"
        "\tsignal: -55.00 dBm\n"
        "\tcapability: ESS Privacy (0x0411)\n"
        "\tSSID: ClubField\n"
        "\tRSN: * Version: 1\n"
        "BSS aa:bb:cc:dd:ee:04(on wlan0)\n"
        "\tsignal: -40.00 dBm\n"
        "\tSSID:\n"
    )
    nets = parse_iw_scan_output(sample)
    assert [n["ssid"] for n in nets] == ["GuestOpen", "ClubField"]
    assert nets[0]["security"] == "Open"
    assert nets[0]["signal"] == 70
    assert nets[1]["security"] == "WPA2"
    assert nets[1]["signal"] == 58
