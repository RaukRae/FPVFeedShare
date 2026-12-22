"""Auto-discovery of HaloOS Wi-Fi RTSP goggles on the hotspot or local Wi-Fi subnet."""

from __future__ import annotations

import concurrent.futures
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


def normalize_rtsp_url(raw: str) -> str:
    """Normalize user-entered RTSP URLs or bare IPs into a valid rtsp:// URL."""
    s = (raw or "").strip()
    if not s:
        return ""
    # Fix common typo: rtsp//:host:port/live -> rtsp://host:port/live
    if s.lower().startswith("rtsp//:"):
        s = "rtsp://" + s[7:]
    elif "://" not in s:
        s = "rtsp://" + s

    parsed = urlparse(s)
    host = parsed.hostname
    if not host:
        return s
    port = parsed.port or 8554
    path = parsed.path if parsed.path and parsed.path != "/" else "/live"
    query = f"?{parsed.query}" if parsed.query else ""
    return f"rtsp://{host}:{port}{path}{query}"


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
    normalized = normalize_rtsp_url(configured_url)
    if normalized:
        candidates.append(normalized)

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


def _tcp_port_open(ip: str, port: int, timeout: float) -> str | None:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return ip
    except OSError:
        return None


def scan_subnet_for_rtsp(
    self_ip: str,
    port: int = 8554,
    connect_timeout: float = 0.25,
) -> str | None:
    """Fast parallel /24 scan for HaloOS RTSP servers (port 8554) on the active Wi-Fi subnet."""
    try:
        addr = ipaddress.ip_address(self_ip)
    except ValueError:
        return None
    if addr.version != 4 or addr.is_loopback or addr.is_multicast:
        return None

    network = ipaddress.ip_network(f"{self_ip}/24", strict=False)
    hosts = [str(h) for h in network.hosts() if str(h) != self_ip]

    open_ips: list[str] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=48) as pool:
        futures = [pool.submit(_tcp_port_open, ip, port, connect_timeout) for ip in hosts]
        for fut in concurrent.futures.as_completed(futures):
            ip = fut.result()
            if ip:
                open_ips.append(ip)

    for ip in open_ips:
        url = f"rtsp://{ip}:{port}/live"
        if probe_rtsp_url(url, timeout=1.0):
            return url
    return None


def find_active_rtsp_url(
    configured_url: str = "",
    self_ip: str = "10.42.0.1",
    timeout: float = 1.2,
    scan_subnet: bool = True,
) -> str | None:
    """Return the first reachable RTSP URL from config, leases/ARP, or /24 subnet scan."""
    for url in discover_rtsp_candidates(configured_url=configured_url, self_ip=self_ip):
        if probe_rtsp_url(url, timeout=timeout):
            return url

    if scan_subnet:
        return scan_subnet_for_rtsp(self_ip=self_ip)
    return None
