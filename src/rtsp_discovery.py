"""Auto-discovery of HaloOS Wi-Fi RTSP goggles on the Pi hotspot subnet."""

from __future__ import annotations

import glob
import ipaddress
import socket
from pathlib import Path
from typing import Iterable
from urllib.parse import urlparse

DEFAULT_LEASE_GLOBS = (
    "/var/lib/misc/dnsmasq.leases",
    "/var/lib/NetworkManager/dnsmasq-*.leases",
)


def _is_valid_client_ip(ip: str, self_ip: str = "10.42.0.1") -> bool:
    if not ip or ip == self_ip:
        return False
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return addr.version == 4 and not addr.is_loopback and not addr.is_multicast


def _parse_dnsmasq_leases(path: Path, self_ip: str) -> list[str]:
    ips: list[str] = []
    if not path.exists():
        return ips
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            parts = line.split()
            # Format: <expiry> <mac> <ip> <hostname> <client-id>
            if len(parts) >= 3 and _is_valid_client_ip(parts[2], self_ip):
                ips.append(parts[2])
    except OSError:
        pass
    return ips


def _parse_arp_table(path: Path = Path("/proc/net/arp"), self_ip: str = "10.42.0.1") -> list[str]:
    ips: list[str] = []
    if not path.exists():
        return ips
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines()[1:]:
            parts = line.split()
            # Format: IP address | HW type | Flags | HW address | Mask | Device
            if len(parts) >= 3 and parts[2] != "0x0" and _is_valid_client_ip(parts[0], self_ip):
                ips.append(parts[0])
    except OSError:
        pass
    return ips


def discover_rtsp_candidates(
    configured_url: str = "",
    self_ip: str = "10.42.0.1",
    lease_files: Iterable[str] | None = None,
) -> list[str]:
    """Return ordered list of candidate RTSP URLs to probe."""
    candidates: list[str] = []
    if configured_url and configured_url.strip():
        candidates.append(configured_url.strip())

    paths: list[Path] = []
    if lease_files is not None:
        paths = [Path(p) for p in lease_files]
    else:
        for pattern in DEFAULT_LEASE_GLOBS:
            paths.extend(Path(p) for p in glob.glob(pattern))

    seen_ips: set[str] = set()
    for p in paths:
        for ip in _parse_dnsmasq_leases(p, self_ip):
            if ip not in seen_ips:
                seen_ips.add(ip)
                candidates.append(f"rtsp://{ip}:8554/live")
                candidates.append(f"rtsp://{ip}/live")

    for ip in _parse_arp_table(self_ip=self_ip):
        if ip not in seen_ips:
            seen_ips.add(ip)
            candidates.append(f"rtsp://{ip}:8554/live")
            candidates.append(f"rtsp://{ip}/live")

    return candidates


def probe_rtsp_url(url: str, timeout: float = 1.5) -> bool:
    """Send a lightweight RTSP OPTIONS request to verify a live stream server."""
    parsed = urlparse(url)
    host = parsed.hostname
    if not host:
        return False
    port = parsed.port or 554
    req = f"OPTIONS {url} RTSP/1.0\r\nCSeq: 1\r\nUser-Agent: FPVFeedShare\r\n\r\n".encode("ascii")
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(req)
            resp = sock.recv(512).decode("ascii", errors="ignore")
            return resp.startswith("RTSP/1.0 200") or "RTSP/1.0" in resp[:32]
    except OSError:
        return False


def find_active_rtsp_url(
    configured_url: str = "",
    self_ip: str = "10.42.0.1",
    timeout: float = 1.2,
) -> str | None:
    """Return the first reachable RTSP URL from config or hotspot leases/ARP."""
    for url in discover_rtsp_candidates(configured_url=configured_url, self_ip=self_ip):
        if probe_rtsp_url(url, timeout=timeout):
            return url
    return None
