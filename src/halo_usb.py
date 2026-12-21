"""HaloOS Fast USB Video protocol client for DJI Goggles 2.

Protocol details match https://halo.racecopter.io/webapp.html (webapp-core.js / webapp.js):
  - DJI USB VID: 0x2ca3
  - ADB bridge interface: class 0xff, subclass 0x42, protocol 0x01
  - Fast USB video interface: class 0xff, subclass 0x48, protocol 0x4f
  - Video framing ("H26S"): [u32le magic='H26S'][u32le length][u32le seq][H.264 Annex-B bytes]
  - Goggles encoder pipeline config: /blackbox/halo/halo_hq_pipe.json
"""

from __future__ import annotations

import base64
import json
import logging
import struct
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

logger = logging.getLogger(__name__)

# USB identifiers
DJI_VID = 0x2CA3
USB_CLASS_VENDOR = 0xFF
ADB_SUBCLASS = 0x42
ADB_PROTO = 0x01
VIDEO_SUBCLASS = 0x48
VIDEO_PROTO = 0x4F

# H26S framing
H26S_MAGIC = 0x53363248  # bytes b"H26S" little-endian
H26S_MAGIC_BYTES = b"H26S"
H26S_HEADER_SIZE = 12
H26S_MAX_FRAME = 8 * 1024 * 1024
VIDEO_READ_BYTES = 64 * 1024

# Default SPS + PPS for DJI Goggles 2 1080p High profile (prepended on IDR frames lacking SPS)
STREAM_PARAMS = bytes.fromhex(
    "00000001"
    "67640034ac4d00f0044fcb35010101400000fa000061a803c70ca800"
    "00000001"
    "68ee3cb000"
)

# Goggles paths
HALO_DIR = "/blackbox/halo"
HQ_PIPE = f"{HALO_DIR}/halo_hq_pipe.json"
TAP_BIN = f"{HALO_DIR}/mdc_tap"
VIDEO_CLEAN_FLAG = f"{HALO_DIR}/video_clean"

SRC_WITH_OSD = "zv900_liveview_lcdc_chn"
SRC_CAMERA_ONLY = "zv900_liveview_pigeon_chn"

# ADB protocol constants
A_CNXN = 0x4E584E43
A_AUTH = 0x48545541
A_OPEN = 0x4E45504F
A_OKAY = 0x59414B4F
A_CLSE = 0x45534C43
A_WRTE = 0x45545257
A_HDR_SIZE = 24
A_VERSION = 0x01000000
A_MAXDATA = 256 * 1024


def encode_adb_header(command: int, arg0: int, arg1: int, payload: bytes = b"") -> bytes:
    """Encode a 24-byte ADB message header."""
    checksum = sum(payload) & 0xFFFFFFFF
    magic = command ^ 0xFFFFFFFF
    return struct.pack("<IIIIII", command, arg0, arg1, len(payload), checksum, magic)


def decode_adb_header(data: bytes) -> Optional[tuple[int, int, int, int, int]]:
    """Decode a 24-byte ADB header; returns (command, arg0, arg1, data_length, checksum) or None."""
    if len(data) != A_HDR_SIZE:
        return None
    command, arg0, arg1, data_length, checksum, magic = struct.unpack("<IIIIII", data)
    if (command ^ 0xFFFFFFFF) != magic:
        return None
    return command, arg0, arg1, data_length, checksum


def h26s_frame(seq: int, payload: bytes) -> bytes:
    """Wrap an H.264 access unit in an H26S frame (useful for tests/mocking)."""
    return struct.pack("<III", H26S_MAGIC, len(payload), seq & 0xFFFFFFFF) + payload


class H26SDeframer:
    """Splits an incoming H26S byte stream into (seq, h264_bytes) frames."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self.resyncs = 0

    def push(self, chunk: bytes) -> list[tuple[int, bytes]]:
        if chunk:
            self._buf.extend(chunk)
        frames: list[tuple[int, bytes]] = []
        offset = 0
        total = len(self._buf)

        while total - offset >= H26S_HEADER_SIZE:
            magic, length, seq = struct.unpack_from("<III", self._buf, offset)
            if magic != H26S_MAGIC or length > H26S_MAX_FRAME:
                self.resyncs += 1
                next_magic = self._buf.find(H26S_MAGIC_BYTES, offset + 1)
                if next_magic < 0:
                    # Keep last 3 bytes in case magic spans chunk boundary.
                    offset = max(offset + 1, total - 3)
                    break
                offset = next_magic
                continue
            if total - offset < H26S_HEADER_SIZE + length:
                break
            start = offset + H26S_HEADER_SIZE
            frames.append((seq, bytes(self._buf[start : start + length])))
            offset = start + length

        if offset:
            del self._buf[:offset]
        return frames


def inspect_access_unit(au: bytes) -> tuple[bool, Optional[bytes]]:
    """Inspect Annex-B H.264 access unit for IDR keyframe and inline SPS NAL."""
    is_key = False
    sps: Optional[bytes] = None
    prev_hdr = -1
    n = len(au)
    i = 0

    while i + 3 < n:
        if au[i] != 0 or au[i + 1] != 0:
            i += 1
            continue
        hdr = -1
        if au[i + 2] == 1:
            hdr = i + 3
        elif au[i + 2] == 0 and au[i + 3] == 1:
            hdr = i + 4
        if hdr < 0 or hdr >= n:
            i += 1
            continue

        if prev_hdr >= 0 and (au[prev_hdr] & 0x1F) == 7 and sps is None:
            sps = au[prev_hdr:i]

        nal_type = au[hdr] & 0x1F
        prev_hdr = hdr
        if nal_type == 5:
            is_key = True
            break
        if nal_type == 1:
            break
        i = hdr

    return is_key, sps


def strip_trailing_aud(au: bytes) -> bytes:
    """Remove trailing 6-byte Annex-B Access Unit Delimiter if present."""
    n = len(au)
    if n >= 6 and au[n - 6 : n - 2] == b"\x00\x00\x00\x01" and (au[n - 2] & 0x1F) == 9:
        return au[: n - 6]
    return au


def prepare_access_unit(au: bytes, cached_params: bytes = STREAM_PARAMS) -> tuple[bytes, bytes]:
    """Normalize an H.264 access unit for continuous streaming.

    Strips trailing AUD, caches SPS/PPS if encountered, and prepends cached SPS/PPS
    to IDR keyframes that lack an inline SPS so late-joining viewers decode immediately.
    Returns (prepared_au, updated_cached_params).
    """
    cleaned = strip_trailing_aud(au)
    is_key, sps = inspect_access_unit(cleaned)
    if is_key and sps is None:
        return cached_params + cleaned, cached_params
    return cleaned, cached_params


def build_hq_pipeline_json(
    with_osd: bool = True,
    stream_mbps: int = 20,
    venc_mode: str = "vision_storage",
) -> str:
    """Build /blackbox/halo/halo_hq_pipe.json matching HaloOS Web App."""
    src_channel = SRC_WITH_OSD if with_osd else SRC_CAMERA_ONLY
    ceiling_mbps = max(5, min(100, round(stream_mbps * 2.0)))
    # OMX bitRate is passed in bits/sec matching the encoder ceiling.
    bit_rate = ceiling_mbps * 1_000_000

    def _url(name: str) -> str:
        return json.dumps({"channel_id": 1, "device": "local_mdc", "name": name, "type": 0})

    port = {"width": 1920, "height": 1080, "colorFormat": "YUV420SP"}
    doc = {
        "Edges": [
            {"fromNode": 0, "fromPort": 0, "toNode": 1, "toPort": 0},
            {"fromNode": 1, "fromPort": 1, "toNode": 2, "toPort": 0},
        ],
        "Nodes": [
            {
                "name": "OMX.dji.video_reader.mdc",
                "nodeId": 0,
                "role": "source",
                "parameter": {
                    "url": _url(src_channel),
                    "portDef": [{**port, "portIndex": 0, "framerate": 3932160, "bufferCount": 6}],
                },
            },
            {
                "name": "OMX.dji.video_encoder.avc.vc8000e",
                "nodeId": 1,
                "role": "filter",
                "parameter": {
                    "portDef": [
                        {**port, "portIndex": 0, "framerate": 3932160},
                        {
                            **port,
                            "portIndex": 1,
                            "codec": "avc",
                            "vencMode": venc_mode,
                            "framerate": 3932160,
                            "bitRate": bit_rate,
                        },
                    ]
                },
            },
            {
                "name": "OMX.dji.iv_renderer.avc.mdc_sender",
                "nodeId": 2,
                "role": "sink",
                "parameter": {
                    "url": _url("halo_hq_chn"),
                    "portDef": [{**port, "portIndex": 0, "codec": "avc"}],
                },
            },
        ],
    }
    return json.dumps(doc, indent=1) + "\n"


def build_watchdog_cmd(pid: int, timeout_sec: int = 20, restore_clean: bool = False) -> str:
    """Dead-man shell command run on goggles; stops encoder if heartbeats stop."""
    t = max(10, min(int(timeout_sec), 600))
    restore = f"{TAP_BIN} --srctype 1 >/dev/null 2>&1; rm -f {VIDEO_CLEAN_FLAG}; " if restore_clean else ""
    return (
        f"trap '' HUP; while read -t {t} x; do [ \"$x\" = q ] && exit 0; done; "
        f"[ -r /proc/{pid}/cmdline ] && tr '\\0' ' ' < /proc/{pid}/cmdline 2>/dev/null "
        f"| grep -q halo_hq_pipe && kill {pid}; {restore}true"
    )


def _shq(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


@dataclass
class UsbInterfaceInfo:
    config_value: int
    iface_num: int
    alt_setting: int
    ep_in: int
    ep_out: Optional[int]


def _find_vendor_interface(device, subclass: int, proto: int, need_out: bool) -> Optional[UsbInterfaceInfo]:
    for cfg in device:
        for intf in cfg:
            if (
                intf.bInterfaceClass != USB_CLASS_VENDOR
                or intf.bInterfaceSubClass != subclass
                or intf.bInterfaceProtocol != proto
            ):
                continue
            ep_in = None
            ep_out = None
            for ep in intf:
                addr = ep.bEndpointAddress
                # Bulk transfer type = 2
                if (ep.bmAttributes & 0x03) != 2:
                    continue
                if (addr & 0x80) and ep_in is None:
                    ep_in = addr
                elif not (addr & 0x80) and ep_out is None:
                    ep_out = addr
            if ep_in is not None and (ep_out is not None or not need_out):
                return UsbInterfaceInfo(
                    config_value=cfg.bConfigurationValue,
                    iface_num=intf.bInterfaceNumber,
                    alt_setting=intf.bAlternateSetting,
                    ep_in=ep_in,
                    ep_out=ep_out,
                )
    return None


class MiniAdbClient:
    """Minimal synchronous ADB-over-pyusb client for talking to HaloOS goggles."""

    def __init__(self, device, adb_if: UsbInterfaceInfo, banner: str = "host::fpvfeedshare") -> None:
        self.device = device
        self.adb_if = adb_if
        self.banner = banner
        self.max_out = 4096
        self._next_id = 1
        self._rx_buf = bytearray()
        self._io_lock = threading.Lock()

    def _write_raw(self, data: bytes) -> None:
        assert self.adb_if.ep_out is not None
        self.device.write(self.adb_if.ep_out, data, timeout=5000)

    def _read_exact(self, n: int, timeout_ms: int = 5000) -> bytes:
        while len(self._rx_buf) < n:
            chunk = bytes(self.device.read(self.adb_if.ep_in, max(4096, n - len(self._rx_buf)), timeout=timeout_ms))
            if not chunk:
                raise TimeoutError("Empty USB read from goggles")
            self._rx_buf.extend(chunk)
        out = bytes(self._rx_buf[:n])
        del self._rx_buf[:n]
        return out

    def _send(self, cmd: int, arg0: int, arg1: int, payload: bytes = b"") -> None:
        self._write_raw(encode_adb_header(cmd, arg0, arg1, payload))
        if payload:
            self._write_raw(payload)

    def _recv(self, timeout_ms: int = 5000) -> tuple[int, int, int, bytes]:
        hdr = decode_adb_header(self._read_exact(A_HDR_SIZE, timeout_ms=timeout_ms))
        if hdr is None:
            raise RuntimeError("Invalid ADB header from goggles")
        cmd, arg0, arg1, data_len, _ = hdr
        payload = self._read_exact(data_len, timeout_ms=timeout_ms) if data_len else b""
        return cmd, arg0, arg1, payload

    def connect(self, timeout_ms: int = 6000) -> None:
        with self._io_lock:
            self._send(A_CNXN, A_VERSION, A_MAXDATA, self.banner.encode("utf-8") + b"\x00")
            cmd, _arg0, arg1, _payload = self._recv(timeout_ms=timeout_ms)
            if cmd == A_AUTH:
                raise RuntimeError("Goggles asked for ADB authorization; USB bridge is locked")
            if cmd != A_CNXN:
                raise RuntimeError(f"Unexpected ADB handshake response: {hex(cmd)}")
            self.max_out = max(4096, min(arg1 or 4096, A_MAXDATA))

    def shell(self, command: str, timeout_ms: int = 8000) -> str:
        """Execute a short shell command and return its stdout/stderr text."""
        with self._io_lock:
            local_id = self._next_id
            self._next_id += 1
            dest = f"shell:{command}\x00".encode("utf-8")
            self._send(A_OPEN, local_id, 0, dest)
            remote_id = 0
            chunks: list[bytes] = []
            deadline = time.monotonic() + (timeout_ms / 1000.0)
            while time.monotonic() < deadline:
                cmd, arg0, arg1, payload = self._recv(timeout_ms=max(500, int((deadline - time.monotonic()) * 1000)))
                if arg1 != local_id:
                    continue
                if cmd == A_OKAY:
                    remote_id = arg0
                elif cmd == A_WRTE:
                    if not remote_id:
                        remote_id = arg0
                    chunks.append(payload)
                    self._send(A_OKAY, local_id, remote_id)
                elif cmd == A_CLSE:
                    if remote_id:
                        self._send(A_CLSE, local_id, remote_id)
                    break
            return b"".join(chunks).decode("utf-8", errors="replace")

    def push_text(self, remote_path: str, content: str) -> None:
        """Write text content to a file on the goggles using base64 over shell."""
        b64 = base64.b64encode(content.encode("utf-8")).decode("ascii")
        self.shell(f"echo {_shq(b64)} | base64 -d > {_shq(remote_path)}")

    def open_watchdog(self, pid: int, restore_clean: bool = False) -> tuple[int, int]:
        """Open a persistent shell running the dead-man watchdog; returns (local_id, remote_id)."""
        with self._io_lock:
            local_id = self._next_id
            self._next_id += 1
            cmd_str = build_watchdog_cmd(pid, timeout_sec=25, restore_clean=restore_clean)
            self._send(A_OPEN, local_id, 0, f"shell:{cmd_str}\x00".encode("utf-8"))
            cmd, arg0, arg1, _ = self._recv(timeout_ms=4000)
            if cmd != A_OKAY or arg1 != local_id:
                raise RuntimeError("Failed to open HaloOS watchdog stream")
            return local_id, arg0

    def watchdog_ping(self, local_id: int, remote_id: int, msg: bytes = b"k\n") -> None:
        with self._io_lock:
            self._send(A_WRTE, local_id, remote_id, msg)
            try:
                self._recv(timeout_ms=1000)
            except Exception:
                pass


def _get_usb_backend():
    """Return a bundled libusb1 backend on Windows when libusb-package is installed."""
    try:
        import libusb_package  # type: ignore[import-not-found]

        return libusb_package.get_libusb1_backend()
    except Exception:
        return None


class HaloUsbStreamer:
    """Detects DJI Goggles 2 with HaloOS and streams raw Annex-B H.264 over USB."""

    @staticmethod
    def is_goggles_present() -> bool:
        """Return True if a DJI Goggles 2 with HaloOS Fast USB Video interface is attached."""
        try:
            import usb.core  # type: ignore[import-not-found]
        except Exception:
            return False
        try:
            backend = _get_usb_backend()
            devices = list(usb.core.find(find_all=True, idVendor=DJI_VID, backend=backend) or [])
            for dev in devices:
                if _find_vendor_interface(dev, VIDEO_SUBCLASS, VIDEO_PROTO, need_out=False) is not None:
                    return True
        except Exception:
            return False
        return False

    def stream_to_pipe(
        self,
        write_fn: Callable[[bytes], None],
        stop_event: threading.Event,
        bitrate_mbps: int = 20,
        with_osd: bool = True,
        screen_share: bool = False,
        on_connected: Optional[Callable[[str], None]] = None,
    ) -> None:
        """Claim USB video interface, start HaloOS encoder, and pump H.264 to write_fn."""
        import usb.core  # type: ignore[import-not-found]
        import usb.util  # type: ignore[import-not-found]

        backend = _get_usb_backend()
        devices = list(usb.core.find(find_all=True, idVendor=DJI_VID, backend=backend) or [])
        dev = None
        video_if = None
        adb_if = None
        for candidate in devices:
            v = _find_vendor_interface(candidate, VIDEO_SUBCLASS, VIDEO_PROTO, need_out=False)
            if v is not None:
                dev = candidate
                video_if = v
                adb_if = _find_vendor_interface(candidate, ADB_SUBCLASS, ADB_PROTO, need_out=True)
                break

        if dev is None or video_if is None:
            raise RuntimeError("No DJI Goggles 2 with HaloOS Fast USB video found")

        claimed_adb = False
        claimed_video = False
        adb_client: Optional[MiniAdbClient] = None
        wd_ids: Optional[tuple[int, int]] = None
        restore_clean = False
        wd_stop = threading.Event()
        wd_thread: Optional[threading.Thread] = None

        try:
            for iface_num in filter(None, [adb_if.iface_num if adb_if else None, video_if.iface_num]):
                try:
                    if dev.is_kernel_driver_active(iface_num):
                        dev.detach_kernel_driver(iface_num)
                except Exception:
                    pass

            usb.util.claim_interface(dev, video_if.iface_num)
            claimed_video = True
            if video_if.alt_setting:
                dev.set_interface_altsetting(video_if.iface_num, video_if.alt_setting)

            if adb_if is not None:
                try:
                    usb.util.claim_interface(dev, adb_if.iface_num)
                    claimed_adb = True
                    adb_client = MiniAdbClient(dev, adb_if)
                    adb_client.connect()

                    if screen_share:
                        share_mbps = max(5, min(50, int(bitrate_mbps)))
                        adb_client.shell(f"echo {share_mbps} > {HALO_DIR}/share_mbps")
                        adb_client.shell(
                            "for p in $(pidof media-launch-1.0 2>/dev/null); do "
                            "tr '\\0' ' ' < /proc/$p/cmdline 2>/dev/null | grep -q halo_share_enc && kill \"$p\"; done; true"
                        )
                    else:
                        # Stop Wi-Fi RTSP encoder and any previous HQ pipeline.
                        adb_client.shell(
                            "for p in $(pidof media-launch-1.0 mdc_tap 2>/dev/null); do "
                            "case \"$(tr '\\0' ' ' < /proc/$p/cmdline 2>/dev/null)\" in "
                            "*halo_rtsp_pipe*|*--rtsp*|*halo_hq_pipe*) kill \"$p\" ;; esac; done; true"
                        )
                        if not with_osd:
                            adb_client.shell(f"{TAP_BIN} --srctype 0 2>&1")
                            adb_client.shell(f"cat /proc/sys/kernel/random/boot_id > {VIDEO_CLEAN_FLAG}")
                            restore_clean = True
                        else:
                            adb_client.shell(f"{TAP_BIN} --srctype 1 2>&1; rm -f {VIDEO_CLEAN_FLAG}")

                        pipe_json = build_hq_pipeline_json(with_osd=with_osd, stream_mbps=bitrate_mbps)
                        adb_client.push_text(HQ_PIPE, pipe_json)
                        adb_client.shell(
                            f"trap '' HUP; (setsid /system/bin/media-launch-1.0 -m -s 2000000000 -c {HQ_PIPE} "
                            f"</dev/null >{HALO_DIR}/hq_launch.log 2>&1 &); sleep 0.5"
                        )
                        pid_out = adb_client.shell(
                            "for p in $(pidof media-launch-1.0 2>/dev/null); do "
                            "tr '\\0' ' ' < /proc/$p/cmdline 2>/dev/null | grep -q halo_hq_pipe && echo $p; done"
                        ).strip()
                        pid_lines = [ln.strip() for ln in pid_out.splitlines() if ln.strip().isdigit()]
                        if pid_lines:
                            pid = int(pid_lines[0])
                            try:
                                wd_ids = adb_client.open_watchdog(pid, restore_clean=restore_clean)

                                def _heartbeat() -> None:
                                    while not wd_stop.wait(5.0):
                                        if adb_client and wd_ids:
                                            try:
                                                adb_client.watchdog_ping(wd_ids[0], wd_ids[1], b"k\n")
                                            except Exception:
                                                break

                                wd_thread = threading.Thread(target=_heartbeat, daemon=True)
                                wd_thread.start()
                            except Exception as exc:
                                logger.warning("HaloOS watchdog unavailable: %s", exc)
                except Exception as exc:
                    logger.warning("ADB setup failed (continuing passive USB read): %s", exc)

            if on_connected:
                on_connected(f"HaloOS Fast USB ({bitrate_mbps} Mb/s{' · Screen Share' if screen_share else ''})")

            deframer = H26SDeframer()
            cached_params = STREAM_PARAMS
            consecutive_timeouts = 0

            while not stop_event.is_set():
                try:
                    data = bytes(dev.read(video_if.ep_in, VIDEO_READ_BYTES, timeout=1500))
                    consecutive_timeouts = 0
                except usb.core.USBTimeoutError:
                    consecutive_timeouts += 1
                    if consecutive_timeouts >= 8:
                        raise RuntimeError("HaloOS USB video stream timed out (no frames received)")
                    continue
                except usb.core.USBError as exc:
                    if getattr(exc, "errno", None) == 32:  # EPIPE / stall
                        try:
                            dev.clear_halt(video_if.ep_in)
                            continue
                        except Exception:
                            pass
                    raise

                for _seq, frame in deframer.push(data):
                    prepared, cached_params = prepare_access_unit(frame, cached_params)
                    if prepared:
                        write_fn(prepared)

        finally:
            wd_stop.set()
            if wd_thread is not None:
                wd_thread.join(timeout=1.0)
            if adb_client is not None and claimed_adb:
                try:
                    if wd_ids is not None:
                        adb_client.watchdog_ping(wd_ids[0], wd_ids[1], b"q\n")
                    if not screen_share:
                        adb_client.shell(
                            "for p in $(pidof media-launch-1.0 2>/dev/null); do "
                            "tr '\\0' ' ' < /proc/$p/cmdline 2>/dev/null | grep -q halo_hq_pipe && kill \"$p\"; done; true"
                        )
                        if restore_clean:
                            adb_client.shell(f"{TAP_BIN} --srctype 1 2>&1; rm -f {VIDEO_CLEAN_FLAG}")
                except Exception:
                    pass
                try:
                    usb.util.release_interface(dev, adb_if.iface_num)  # type: ignore[union-attr]
                except Exception:
                    pass
            if claimed_video:
                try:
                    usb.util.release_interface(dev, video_if.iface_num)
                except Exception:
                    pass
