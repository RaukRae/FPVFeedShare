"""Background ingest supervisor for USB, Wi-Fi RTSP, and Demo streams into MediaMTX."""

from __future__ import annotations

import logging
import shutil
import socket
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Optional

import httpx

from .config import ConfigManager
from .halo_usb import HaloUsbStreamer
from .rtsp_discovery import find_active_rtsp_url

logger = logging.getLogger(__name__)

VIEWER_COUNT_TTL_SEC = 1.0


def _is_mediamtx_reachable(port: int, timeout: float = 0.4) -> bool:
    """Return True if MediaMTX is accepting TCP connections on localhost:port."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def _drain_stderr(proc: subprocess.Popen[bytes], lines: deque[str]) -> None:
    if proc.stderr is None:
        return
    try:
        for raw in iter(proc.stderr.readline, b""):
            text = raw.decode("utf-8", errors="replace").strip()
            if text:
                lines.append(text)
    except Exception:
        pass


def _read_cpu_temp_c() -> float | None:
    thermal = Path("/sys/class/thermal/thermal_zone0/temp")
    if not thermal.exists():
        return None
    try:
        return round(int(thermal.read_text(encoding="utf-8").strip()) / 1000.0, 1)
    except (OSError, ValueError):
        return None


def _detect_h264_encoder(ffmpeg_bin: str) -> str:
    """Prefer Raspberry Pi 4B hardware encoder h264_v4l2m2m when available."""
    try:
        res = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if "h264_v4l2m2m" in res.stdout:
            return "h264_v4l2m2m"
    except Exception:
        pass
    return "libx264"


class IngestManager:
    """Supervises video input (USB / RTSP / Demo) and republishes to MediaMTX."""

    def __init__(
        self,
        config_manager: ConfigManager,
        on_status_change: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> None:
        self.config_manager = config_manager
        self.on_status_change = on_status_change
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._restart_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._ffmpeg_proc: Optional[subprocess.Popen[bytes]] = None
        self._usb_streamer = HaloUsbStreamer()
        self._ffmpeg_bin = shutil.which("ffmpeg")
        self._hw_encoder: Optional[str] = None

        self._state = "standby"
        self._active_source = "none"
        self._source_detail = "Waiting for DJI Goggles 2 (USB or Wi-Fi RTSP)"
        self._started_at: Optional[float] = None
        self._last_error = ""
        self._usb_detected = False

        # Shared by every open page, so extra devices don't add extra MediaMTX queries.
        self._viewer_lock = threading.Lock()
        self._viewer_count = 0
        self._viewer_checked_at: Optional[float] = None
        self._api_client = httpx.Client(timeout=0.35, trust_env=False)

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._run_loop, name="fpv-ingest", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._restart_event.set()
        self._terminate_ffmpeg()
        if self._thread is not None:
            self._thread.join(timeout=3.0)

    def restart(self) -> None:
        """Signal the supervisor to tear down the active stream and restart with new config."""
        self._restart_event.set()
        self._terminate_ffmpeg()

    def _set_state(
        self,
        state: str,
        active_source: str = "none",
        source_detail: str = "",
        last_error: str = "",
    ) -> None:
        with self._lock:
            changed = (
                state != self._state
                or active_source != self._active_source
                or source_detail != self._source_detail
                or last_error != self._last_error
            )
            self._state = state
            self._active_source = active_source
            self._source_detail = source_detail
            self._last_error = last_error
            if state == "live" and self._started_at is None:
                self._started_at = time.monotonic()
            elif state != "live":
                self._started_at = None
        if changed and self.on_status_change:
            try:
                self.on_status_change(self.get_status())
            except Exception:
                pass

    def _terminate_ffmpeg(self) -> None:
        with self._lock:
            proc = self._ffmpeg_proc
            self._ffmpeg_proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _get_encoder(self) -> str:
        if self._hw_encoder is None:
            self._hw_encoder = _detect_h264_encoder(self._ffmpeg_bin) if self._ffmpeg_bin else "libx264"
        return self._hw_encoder

    def _build_encode_args(self, cfg: dict[str, Any], source_kind: str) -> list[str]:
        stream_cfg = cfg["stream"]
        preset = stream_cfg["preset"]
        ov = cfg["overlay"]

        if preset == "friends" and not (source_kind == "rtsp" and ov.get("burn_in_rtsp")):
            return ["-c:v", "copy", "-bsf:v", "dump_extra"]

        height = int(stream_cfg["gathering_height"])
        fps = int(stream_cfg["gathering_fps"])
        bitrate_k = int(stream_cfg["gathering_bitrate_kbps"])
        encoder = self._get_encoder()

        args: list[str] = ["-sws_flags", "fast_bilinear", "-vf", f"scale=-2:{height}", "-r", str(fps)]
        if encoder == "h264_v4l2m2m":
            args += [
                "-c:v", "h264_v4l2m2m",
                "-b:v", f"{bitrate_k}k",
                "-g", str(fps),
                "-bf", "0",
                "-pix_fmt", "yuv420p",
            ]
        else:
            args += [
                "-c:v", "libx264",
                "-preset", "ultrafast",
                "-tune", "zerolatency",
                "-profile:v", "baseline",
                "-b:v", f"{bitrate_k}k",
                "-maxrate", f"{int(bitrate_k * 1.2)}k",
                "-bufsize", f"{bitrate_k}k",
                "-g", str(fps),
                "-keyint_min", str(fps),
                "-pix_fmt", "yuv420p",
            ]
        return args

    def _build_ffmpeg_cmd(self, cfg: dict[str, Any], source_kind: str, rtsp_url: str = "") -> list[str]:
        assert self._ffmpeg_bin is not None
        out_port = int(cfg["stream"]["mediamtx_rtsp_port"])
        out_url = f"rtsp://127.0.0.1:{out_port}/live"

        cmd = [self._ffmpeg_bin, "-hide_banner", "-loglevel", "warning"]

        if source_kind == "usb":
            cmd += [
                "-fflags", "+genpts+nobuffer",
                "-flags", "low_delay",
                "-use_wallclock_as_timestamps", "1",
                "-probesize", "500000",
                "-analyzeduration", "1000000",
                "-f", "h264",
                "-framerate", "50",
                "-i", "pipe:0",
            ]
        elif source_kind == "rtsp":
            cmd += [
                "-fflags", "+genpts+nobuffer+discardcorrupt",
                "-flags", "low_delay",
                "-max_delay", "200000",
                "-probesize", "500000",
                "-analyzeduration", "1000000",
                "-rtsp_transport", "tcp",
                "-i", rtsp_url,
            ]
        elif source_kind == "demo":
            fps = int(cfg["stream"]["gathering_fps"])
            cmd += [
                "-re",
                "-f", "lavfi",
                "-i", f"testsrc2=size=1280x720:rate={fps}",
            ]

        # Optional server-side burn-in for RTSP gathering mode
        ov = cfg["overlay"]
        extra_inputs: list[str] = []
        filter_complex: str | None = None
        if source_kind == "rtsp" and ov.get("burn_in_rtsp") and ov.get("enabled"):
            logo_path = self.config_manager.asset_path(ov.get("logo_filename", "")) if ov.get("logo_filename") else None
            frame_path = (
                self.config_manager.asset_path(ov.get("frame_filename", ""))
                if ov.get("frame_style") == "custom" and ov.get("frame_filename")
                else None
            )
            chain = f"[0:v]scale=-2:{int(cfg['stream']['gathering_height'])}[base]"
            last = "base"
            idx = 1
            if frame_path and frame_path.exists():
                extra_inputs += ["-i", str(frame_path)]
                chain += f";[{idx}:v]scale=-2:{int(cfg['stream']['gathering_height'])}[frm];[{last}][frm]overlay=0:0[vfrm]"
                last = "vfrm"
                idx += 1
            if logo_path and logo_path.exists():
                extra_inputs += ["-i", str(logo_path)]
                sz = int(ov.get("logo_size_px", 96))
                pos_map = {
                    "top-left": "24:24",
                    "top-right": "W-w-24:24",
                    "bottom-left": "24:H-h-24",
                    "bottom-right": "W-w-24:H-h-24",
                }
                xy = pos_map.get(ov.get("logo_position", "top-left"), "24:24")
                chain += f";[{idx}:v]scale={sz}:-1[lg];[{last}][lg]overlay={xy}[vout]"
                last = "vout"
                idx += 1
            if extra_inputs:
                cmd += extra_inputs
                filter_complex = chain
                cmd += ["-filter_complex", filter_complex, "-map", f"[{last}]"]

        if filter_complex:
            encode_args = [a for a in self._build_encode_args(cfg, source_kind)]
            # Drop redundant -vf scale since filter_complex already scaled.
            if "-vf" in encode_args:
                i = encode_args.index("-vf")
                del encode_args[i : i + 2]
            cmd += encode_args
        elif source_kind == "demo":
            cmd += [
                "-c:v", "libx264",
                "-preset", "ultrafast",
                "-tune", "zerolatency",
                "-profile:v", "baseline",
                "-b:v", "2000k",
                "-g", "30",
                "-pix_fmt", "yuv420p",
            ]
        else:
            cmd += self._build_encode_args(cfg, source_kind)

        cmd += ["-an", "-f", "rtsp", "-rtsp_transport", "tcp", out_url]
        return cmd

    def _run_usb_session(self, cfg: dict[str, Any]) -> None:
        if not self._ffmpeg_bin:
            self._set_state("error", "usb", "FFmpeg not installed", "Install ffmpeg on the Pi to stream USB video.")
            self._restart_event.wait(3.0)
            return

        rtsp_port = int(cfg["stream"]["mediamtx_rtsp_port"])
        if not _is_mediamtx_reachable(rtsp_port):
            self._set_state(
                "error",
                "usb",
                "MediaMTX not running",
                f"MediaMTX is not running on port {rtsp_port}. On Windows, start with .\\run-windows.ps1 (or run mediamtx.exe pi\\mediamtx.yml).",
            )
            self._restart_event.wait(2.5)
            return

        inp = cfg["input"]
        cmd = self._build_ffmpeg_cmd(cfg, "usb")
        logger.info("Starting USB ingest: %s", " ".join(cmd))
        self._set_state("connecting", "usb", "Connecting to HaloOS Fast USB...")
        stderr_lines: deque[str] = deque(maxlen=5)
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        threading.Thread(target=_drain_stderr, args=(proc, stderr_lines), daemon=True).start()
        with self._lock:
            self._ffmpeg_proc = proc

        stop_usb = threading.Event()

        def _write(chunk: bytes) -> None:
            if self._stop_event.is_set() or self._restart_event.is_set() or proc.poll() is not None:
                stop_usb.set()
                raise BrokenPipeError("FFmpeg stopped")
            assert proc.stdin is not None
            proc.stdin.write(chunk)
            proc.stdin.flush()

        def _on_connected(detail: str) -> None:
            self._set_state("live", "usb", detail)

        try:
            self._usb_streamer.stream_to_pipe(
                write_fn=_write,
                stop_event=stop_usb,
                bitrate_mbps=int(inp["usb_bitrate_mbps"]),
                with_osd=bool(inp["usb_osd"]),
                screen_share=bool(inp["usb_screen_share"]),
                on_connected=_on_connected,
            )
        except BrokenPipeError:
            pass
        except Exception as exc:
            if not self._restart_event.is_set() and not self._stop_event.is_set():
                logger.warning("USB ingest ended: %s", exc)
                self._set_state("error", "usb", "USB stream interrupted", str(exc))
                self._restart_event.wait(1.5)
        finally:
            stop_usb.set()
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            self._terminate_ffmpeg()

    def _run_subprocess_session(self, cfg: dict[str, Any], source_kind: str, rtsp_url: str = "") -> None:
        if not self._ffmpeg_bin:
            detail = "Demo mode active (UI preview)" if source_kind == "demo" else "FFmpeg not installed"
            self._set_state(
                "standby" if source_kind == "demo" else "error",
                source_kind,
                detail,
                "" if source_kind == "demo" else "Install ffmpeg to forward RTSP streams.",
            )
            self._restart_event.wait(2.5)
            return

        rtsp_port = int(cfg["stream"]["mediamtx_rtsp_port"])
        if not _is_mediamtx_reachable(rtsp_port):
            self._set_state(
                "error",
                source_kind,
                "MediaMTX not running",
                f"MediaMTX is not running on port {rtsp_port}. On Windows, start with .\\run-windows.ps1 (or run mediamtx.exe pi\\mediamtx.yml).",
            )
            self._restart_event.wait(2.5)
            return

        cmd = self._build_ffmpeg_cmd(cfg, source_kind, rtsp_url=rtsp_url)
        logger.info("Starting %s ingest: %s", source_kind, " ".join(cmd))
        label = "Demo Test Pattern (720p)" if source_kind == "demo" else f"Wi-Fi RTSP ({rtsp_url})"
        self._set_state("connecting", source_kind, f"Connecting to {label}...")
        stderr_lines: deque[str] = deque(maxlen=5)
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        stderr_thread = threading.Thread(target=_drain_stderr, args=(proc, stderr_lines), daemon=True)
        stderr_thread.start()
        with self._lock:
            self._ffmpeg_proc = proc

        # Promote to live once FFmpeg stays healthy briefly.
        start = time.monotonic()
        while not self._stop_event.is_set() and not self._restart_event.is_set():
            if proc.poll() is not None:
                stderr_thread.join(timeout=0.5)
                last_err = stderr_lines[-1] if stderr_lines else f"FFmpeg exited ({proc.returncode})"
                self._set_state("error", source_kind, f"{label} disconnected", last_err)
                self._restart_event.wait(2.0)
                break
            if time.monotonic() - start > 1.2:
                self._set_state("live", source_kind, label)
            time.sleep(0.4)

        self._terminate_ffmpeg()

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            self._restart_event.clear()
            cfg = self.config_manager.get()
            mode = cfg["input"]["mode"]
            self._usb_detected = self._usb_streamer.is_goggles_present()

            if cfg["stream"].get("demo_mode"):
                self._run_subprocess_session(cfg, "demo")
                continue

            if mode in ("auto", "usb") and self._usb_detected:
                self._run_usb_session(cfg)
                continue

            if mode in ("auto", "rtsp"):
                active_ip = self.config_manager.get_public()["hotspot"].get("effective_ip") or cfg["hotspot"].get("ip", "10.42.0.1")
                rtsp_url = find_active_rtsp_url(
                    configured_url=cfg["input"].get("rtsp_url", ""),
                    self_ip=active_ip,
                )
                if rtsp_url:
                    self._run_subprocess_session(cfg, "rtsp", rtsp_url=rtsp_url)
                    continue

            if mode == "usb":
                msg = "Waiting for DJI Goggles 2 on USB-A port (Fast USB video ON)"
            elif mode == "rtsp":
                msg = "Waiting for HaloOS Wi-Fi RTSP stream on hotspot"
            else:
                msg = "Waiting for DJI Goggles 2 (plug USB cable or enable Wi-Fi RTSP)"
            self._set_state("standby", "none", msg)
            self._restart_event.wait(2.0)

    def _query_mediamtx_viewers(self, api_port: int) -> int:
        try:
            resp = self._api_client.get(f"http://127.0.0.1:{api_port}/v3/paths/get/live")
            if resp.status_code == 200:
                data = resp.json()
                readers = data.get("readers")
                if isinstance(readers, list):
                    return len(readers)
                if isinstance(data.get("numReaders"), int):
                    return data["numReaders"]
        except Exception:
            pass
        return 0

    def _get_viewer_count(self, api_port: int) -> int:
        with self._viewer_lock:
            checked_at = self._viewer_checked_at
            if checked_at is None or time.monotonic() - checked_at >= VIEWER_COUNT_TTL_SEC:
                self._viewer_count = self._query_mediamtx_viewers(api_port)
                self._viewer_checked_at = time.monotonic()
            return self._viewer_count

    def get_status(self) -> dict[str, Any]:
        cfg = self.config_manager.get()
        # Query MediaMTX before taking the lock so a slow reply can't stall the ingest thread.
        viewer_count = self._get_viewer_count(int(cfg["stream"]["mediamtx_api_port"]))
        with self._lock:
            uptime = round(time.monotonic() - self._started_at, 1) if self._started_at else 0.0
            status = {
                "state": self._state,
                "active_source": self._active_source,
                "source_detail": self._source_detail,
                "preset": cfg["stream"]["preset"],
                "input_mode": cfg["input"]["mode"],
                "uptime_sec": uptime,
                "usb_detected": self._usb_detected,
                "last_error": self._last_error,
                "ffmpeg_available": self._ffmpeg_bin is not None,
                "hw_encoder": self._hw_encoder or "unknown",
                "viewer_count": viewer_count,
                "system_stats": {
                    "cpu_temp_c": _read_cpu_temp_c(),
                },
            }
        return status
