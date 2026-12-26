"""FastAPI server for FPVFeedShare — Viewer, HDMI Kiosk, Admin UI, QR codes, and SSE."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import tarfile
import threading
import time
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
import uvicorn
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import APP_VERSION, case_fan, system_access
from .config import ConfigManager, PROJECT_ROOT, is_safe_filename
from .ingest_manager import IngestManager
from .qr_gen import generate_qr_png_bytes, generate_qr_svg, viewer_url, wifi_qr_payload
from .wifi_manager import apply_network_mode, get_wifi_status, is_nmcli_available, scan_wifi_networks

logger = logging.getLogger("fpvfeedshare")

WEB_DIR = PROJECT_ROOT / "web"
STATIC_DIR = WEB_DIR / "static"
TEMPLATES_DIR = WEB_DIR / "templates"

ALLOWED_LOGO_EXT = {".png", ".svg", ".webp", ".jpg", ".jpeg"}
ALLOWED_FRAME_EXT = {".png", ".webp"}
MAX_LOGO_BYTES = 5 * 1024 * 1024
MAX_FRAME_BYTES = 10 * 1024 * 1024
MAX_UPDATE_BYTES = 25 * 1024 * 1024
UPDATE_STALE_SECONDS = 15 * 60
SHUTDOWN_GRACE_SECONDS = 3
ADMIN_COOKIE = "fpv_admin_session"
MIN_PASSWORD_LENGTH = 8


class EventBroadcaster:
    """Thread-safe pub/sub broker for Server-Sent Events (SSE)."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._subscribers: set[asyncio.Queue[tuple[str, dict[str, Any]]]] = set()

    def attach_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self) -> asyncio.Queue[tuple[str, dict[str, Any]]]:
        q: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(maxsize=32)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[tuple[str, dict[str, Any]]]) -> None:
        self._subscribers.discard(q)

    def publish(self, event: str, payload: dict[str, Any]) -> None:
        if not self._subscribers:
            return
        if self._loop and self._loop.is_running():
            def _push() -> None:
                for q in list(self._subscribers):
                    try:
                        q.put_nowait((event, payload))
                    except asyncio.QueueFull:
                        try:
                            q.get_nowait()
                            q.put_nowait((event, payload))
                        except Exception:
                            pass
            self._loop.call_soon_threadsafe(_push)


def _versioned_static_url(match: re.Match[str]) -> str:
    path = STATIC_DIR / match[1]
    if not path.is_file():
        return match[0]
    return f"{match[0]}?v={hashlib.sha256(path.read_bytes()).hexdigest()[:12]}"


def _read_template(name: str) -> str:
    path = TEMPLATES_DIR / name
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Template {name} missing")
    # Phones have no hard refresh, so give changed scripts and styles a new address.
    return re.sub(r"/static/([\w.-]+)", _versioned_static_url, path.read_text(encoding="utf-8"))


def create_app(
    data_dir: str | Path | None = None,
    start_ingest: bool | None = None,
) -> FastAPI:
    """Application factory so tests can inject a temporary data directory."""
    if start_ingest is None:
        start_ingest = os.environ.get("FPVFEED_DISABLE_INGEST", "0") != "1"

    cfg_mgr = ConfigManager(data_dir=data_dir)
    cfg_mgr.ensure_setup_code()
    broadcaster = EventBroadcaster()
    ingest = IngestManager(
        config_manager=cfg_mgr,
        on_status_change=lambda st: broadcaster.publish("status", st),
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        system_access.prepare_on_startup(cfg_mgr)
        broadcaster.attach_loop(asyncio.get_running_loop())
        if start_ingest:
            ingest.start()
        yield
        if start_ingest:
            ingest.stop()

    app = FastAPI(title="FPVFeedShare", version=APP_VERSION, lifespan=lifespan)
    app.state.config_manager = cfg_mgr
    app.state.ingest = ingest
    app.state.broadcaster = broadcaster
    sessions: set[str] = set()
    scan_lock = threading.Lock()
    last_scan: dict[str, Any] = {"finished_at": None, "networks": []}
    wifi_switch_lock = threading.Lock()

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        """Tell the admin panel what failed; the full traceback still goes to the server log."""
        reason = type(exc).__name__
        if isinstance(exc, OSError) and exc.strerror:
            reason = exc.strerror
        return JSONResponse({"detail": f"Internal server error: {reason}"}, status_code=500)

    def is_authenticated(request: Request) -> bool:
        token = request.cookies.get(ADMIN_COOKIE, "")
        return bool(token and token in sessions)

    def require_admin(request: Request) -> None:
        if not is_authenticated(request):
            raise HTTPException(status_code=401, detail="Admin authentication required")

    def start_session(resp: JSONResponse) -> None:
        token = secrets.token_urlsafe(32)
        sessions.add(token)
        resp.set_cookie(
            key=ADMIN_COOKIE,
            value=token,
            httponly=True,
            samesite="lax",
            path="/",
        )

    def check_new_password(password: str) -> None:
        """Reject passwords that a guest on the Wi-Fi already knows or could quickly guess."""
        if len(password) < MIN_PASSWORD_LENGTH:
            raise HTTPException(
                status_code=400,
                detail=f"Password must be at least {MIN_PASSWORD_LENGTH} characters",
            )
        if password in {cfg_mgr.get()["hotspot"]["password"], system_access.PUBLIC_DEFAULT_PASSWORD}:
            raise HTTPException(status_code=400, detail="Password must be different from the Wi-Fi password")

    def check_hotspot_patch(patch: dict[str, Any]) -> None:
        """Guests get the hotspot password, so it must not become the admin password."""
        hotspot = patch.get("hotspot")
        if not isinstance(hotspot, dict) or "password" not in hotspot:
            return
        new = str(hotspot["password"])[:63]
        if new != cfg_mgr.get()["hotspot"]["password"] and cfg_mgr.check_admin_password(new):
            raise HTTPException(
                status_code=400, detail="Hotspot password must be different from the admin password"
            )

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    # ------------------------------------------------------------------ HTML views

    @app.get("/", response_class=HTMLResponse)
    async def viewer_page() -> HTMLResponse:
        return HTMLResponse(_read_template("viewer.html"), headers={"Cache-Control": "no-cache"})

    @app.get("/hdmi", response_class=HTMLResponse)
    async def hdmi_page() -> HTMLResponse:
        return HTMLResponse(_read_template("hdmi.html"), headers={"Cache-Control": "no-cache"})

    @app.get("/admin", response_class=HTMLResponse)
    async def admin_page() -> HTMLResponse:
        return HTMLResponse(_read_template("admin.html"), headers={"Cache-Control": "no-cache"})

    # ------------------------------------------------------------------ Admin Auth

    @app.get("/api/admin/auth")
    async def admin_auth_status(request: Request) -> JSONResponse:
        return JSONResponse({
            "password_set": cfg_mgr.is_admin_password_set(),
            "authenticated": is_authenticated(request),
        })

    @app.post("/api/admin/login")
    async def admin_login(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
        password = str(body.get("password", "")) if isinstance(body, dict) else ""
        if not cfg_mgr.is_admin_password_set():
            raise HTTPException(status_code=409, detail="Set an admin password with the setup code first")
        if not cfg_mgr.check_admin_password(password):
            raise HTTPException(status_code=401, detail="Incorrect admin password")
        resp = JSONResponse({"ok": True, "password_set": True})
        start_session(resp)
        return resp

    @app.get("/api/admin/setup-code")
    async def admin_setup_code(request: Request) -> JSONResponse:
        """Give the setup code to the Pi's own HDMI kiosk only, never to a device on the network."""
        if request.client is None or request.client.host not in {"127.0.0.1", "::1"}:
            raise HTTPException(status_code=403, detail="Only shown on the Pi's own HDMI screen")
        return JSONResponse({"setup_code": cfg_mgr.get_setup_code()}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/setup")
    async def admin_setup(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="JSON body must be an object")
        if cfg_mgr.is_admin_password_set():
            raise HTTPException(status_code=409, detail="An admin password is already set")
        if not cfg_mgr.check_setup_code(str(body.get("setup_code", ""))):
            raise HTTPException(status_code=401, detail="Incorrect setup code")
        new_password = str(body.get("new_password", ""))
        check_new_password(new_password)

        cfg_mgr.set_admin_password(new_password)
        system_access.sync_setup_code_file(cfg_mgr)
        sessions.clear()
        broadcaster.publish("config", cfg_mgr.get_public())
        resp = JSONResponse({"ok": True, "password_set": True})
        start_session(resp)
        return resp

    @app.post("/api/admin/logout")
    async def admin_logout(request: Request) -> JSONResponse:
        token = request.cookies.get(ADMIN_COOKIE, "")
        sessions.discard(token)
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(key=ADMIN_COOKIE, path="/")
        return resp

    @app.post("/api/admin/password")
    async def admin_set_password(request: Request) -> JSONResponse:
        require_admin(request)
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="JSON body must be an object")
        current_password = str(body.get("current_password", ""))
        new_password = str(body.get("new_password", ""))

        if not cfg_mgr.check_admin_password(current_password):
            raise HTTPException(status_code=401, detail="Current password is incorrect")
        check_new_password(new_password)

        cfg_mgr.set_admin_password(new_password)
        sessions.clear()
        broadcaster.publish("config", cfg_mgr.get_public())

        resp = JSONResponse({"ok": True, "password_set": True})
        start_session(resp)
        return resp

    # ------------------------------------------------------------------ Config & Status

    @app.get("/api/config")
    async def get_config() -> JSONResponse:
        return JSONResponse(cfg_mgr.get_public())

    @app.put("/api/config")
    async def update_config(request: Request) -> JSONResponse:
        require_admin(request)
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="JSON body must be an object")
        check_hotspot_patch(body)
        try:
            new_cfg, ingest_changed = cfg_mgr.update(body)
        except Exception as exc:
            logger.exception("Failed to save config update")
            raise HTTPException(status_code=500, detail=f"Failed to save settings: {exc}") from exc
        broadcaster.publish("config", new_cfg)
        if ingest_changed and start_ingest:
            await run_in_threadpool(ingest.restart)
        return JSONResponse({"config": new_cfg, "ingest_restarted": bool(ingest_changed and start_ingest)})

    def _status_payload() -> dict[str, Any]:
        st = ingest.get_status()
        st["version"] = APP_VERSION
        return st

    @app.get("/api/status")
    def get_status() -> JSONResponse:
        return JSONResponse(_status_payload())

    @app.post("/api/restart")
    def restart_ingest(request: Request) -> JSONResponse:
        require_admin(request)
        if start_ingest:
            ingest.restart()
        return JSONResponse({"ok": True})

    @app.get("/api/system/ssh")
    def ssh_status(request: Request) -> JSONResponse:
        require_admin(request)
        return JSONResponse(system_access.ssh_status())

    @app.post("/api/system/ssh")
    async def ssh_set_password(request: Request) -> JSONResponse:
        require_admin(request)
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
        password = str(body.get("password", "")) if isinstance(body, dict) else ""
        check_new_password(password)
        if not password.isprintable():
            raise HTTPException(status_code=400, detail="Password contains unsupported characters")
        status = system_access.ssh_status()
        if not status["available"]:
            raise HTTPException(status_code=409, detail="The SSH password can only be set on the Raspberry Pi")
        try:
            system_access.set_ssh_password(status["user"], password)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.exception("Failed to set the SSH password")
            raise HTTPException(status_code=500, detail="Could not set the SSH password") from exc
        return JSONResponse(system_access.ssh_status())

    @app.get("/api/system/fan")
    def fan_status(request: Request) -> JSONResponse:
        require_admin(request)
        return JSONResponse(case_fan.fan_status())

    @app.post("/api/system/fan/test")
    def fan_test(request: Request) -> JSONResponse:
        require_admin(request)
        status = case_fan.fan_status()
        if status["state"] == "not_running":
            raise HTTPException(status_code=409, detail=status["message"])
        try:
            case_fan.request_test()
        except OSError as exc:
            logger.exception("Could not request a fan test")
            raise HTTPException(status_code=500, detail="Could not start the fan test") from exc
        return JSONResponse(status)

    @app.post("/api/system/power")
    async def system_power(request: Request) -> JSONResponse:
        require_admin(request)
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
        action = str(body.get("action", "")).strip().lower() if isinstance(body, dict) else ""
        if action not in {"shutdown", "reboot"}:
            raise HTTPException(status_code=400, detail="action must be 'shutdown' or 'reboot'")

        is_linux = os.name == "posix" and Path("/sys").exists()
        systemctl = shutil.which("systemctl") if is_linux else None
        if not systemctl:
            return JSONResponse({
                "ok": True,
                "applied_live": False,
                "message": "Power control runs on the Raspberry Pi 4B.",
            })

        cmd = [systemctl, "poweroff" if action == "shutdown" else "reboot"]

        def _exec_later() -> None:
            time.sleep(0.6)
            subprocess.run(cmd, check=False)

        threading.Thread(target=_exec_later, name="fpv-power", daemon=True).start()
        return JSONResponse({
            "ok": True,
            "applied_live": True,
            "message": "Shutting down Raspberry Pi safely…" if action == "shutdown" else "Rebooting Raspberry Pi…",
        })

    # pi/apply-update.sh writes the same file, so the result survives the server restart.
    update_status_path = cfg_mgr.data_dir / "update-status.json"

    def write_update_status(update_id: str, state: str, message: str) -> None:
        payload = {"id": update_id, "state": state, "message": message, "time": int(time.time())}
        tmp = update_status_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(update_status_path)

    def read_update_status() -> dict[str, Any]:
        status: dict[str, Any] = {"id": "", "state": "none", "message": "", "time": 0}
        try:
            saved = json.loads(update_status_path.read_text(encoding="utf-8"))
            status = {"id": str(saved["id"]), "state": str(saved["state"]),
                      "message": str(saved["message"]), "time": int(saved["time"])}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.warning("Could not read %s: %s", update_status_path, exc)
        # The Pi may have lost power halfway through.
        if status["state"] == "running" and abs(time.time() - status["time"]) > UPDATE_STALE_SECONDS:
            status.update(state="failed", message="The update was interrupted before it finished.")
        return status

    @app.post("/api/system/update/upload")
    async def system_update_upload(request: Request, file: UploadFile = File(...)) -> JSONResponse:
        require_admin(request)
        raw_name = (file.filename or "update.zip").lower()
        if raw_name.endswith(".tar.gz") or raw_name.endswith(".tgz"):
            suffix = ".tar.gz"
        elif raw_name.endswith(".zip"):
            suffix = ".zip"
        else:
            raise HTTPException(status_code=400, detail="Upload a .zip or .tar.gz archive")

        data = await file.read(MAX_UPDATE_BYTES + 1)
        if not data:
            raise HTTPException(status_code=400, detail="Uploaded archive is empty")
        if len(data) > MAX_UPDATE_BYTES:
            raise HTTPException(status_code=413, detail="Archive exceeds 25 MB limit")

        # src/server.py may sit at the top or inside one folder, as in GitHub's Download ZIP.
        # Keep this in step with pi/apply-update.sh.
        try:
            if suffix == ".zip":
                with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
                    names = [n.replace("\\", "/") for n in zf.namelist()]
            else:
                with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
                    names = [m.name for m in tf.getmembers()]
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid archive: {exc}") from exc

        parts = [n.removeprefix("./").split("/") for n in names]
        if not any(p[-2:] == ["src", "server.py"] and len(p) <= 3 for p in parts):
            raise HTTPException(status_code=400, detail="Archive does not look like FPVFeedShare (missing src/server.py)")

        apply_script = Path("/opt/fpvfeedshare/pi/apply-update.sh")
        systemd_run = shutil.which("systemd-run")
        if not (os.name == "posix" and apply_script.exists() and systemd_run):
            return JSONResponse({
                "ok": True,
                "applied_live": False,
                "message": "Update archive validated. Live updates run on the Raspberry Pi 4B.",
            })

        if read_update_status()["state"] == "running":
            raise HTTPException(status_code=409, detail="Another update is still being installed")

        update_id = secrets.token_urlsafe(16)
        write_update_status(update_id, "running", "Installing the update")
        try:
            archive_path = Path(f"/tmp/fpvfeed-upload{suffix}")
            archive_path.write_bytes(data)

            # Copy the script outside /opt/fpvfeedshare/pi so it cannot delete itself mid-run.
            tmp_script = Path("/tmp/fpvfeed-apply-update.sh")
            shutil.copy2(apply_script, tmp_script)

            # Run in a separate transient unit so restarting fpvfeed-server won't kill the updater.
            await run_in_threadpool(
                subprocess.run,
                [
                    systemd_run,
                    "--no-block",
                    "--collect",
                    "--unit=fpvfeed-updater",
                    "/bin/bash",
                    str(tmp_script),
                    str(archive_path),
                    update_id,
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.exception("Could not start the updater: %s", getattr(exc, "stderr", None) or exc)
            write_update_status(update_id, "failed", "The updater could not be started.")
            raise HTTPException(status_code=500, detail="The updater could not be started") from exc

        return JSONResponse({
            "ok": True,
            "applied_live": True,
            "update_id": update_id,
            "message": "Update uploaded. Installing it now…",
        })

    @app.get("/api/system/update/status")
    def system_update_status(request: Request, id: str = "") -> JSONResponse:
        """Result of the last update.

        The restart signs every admin out, so the page that started an update may also read
        its result with the update's random id.
        """
        status = read_update_status()
        if not (id and secrets.compare_digest(id.encode(), status["id"].encode())):
            require_admin(request)
        return JSONResponse(
            {key: status[key] for key in ("state", "message", "time")},
            headers={"Cache-Control": "no-store"},
        )

    # ------------------------------------------------------------------ SSE live updates

    @app.get("/api/events")
    async def sse_events(request: Request) -> StreamingResponse:
        q = broadcaster.subscribe()

        async def event_stream() -> AsyncIterator[str]:
            try:
                # Immediately push initial snapshot so pages render without flicker.
                pub = cfg_mgr.get_public()
                last_qr_sig = (
                    pub.get("hotspot", {}).get("effective_ip"),
                    pub.get("hotspot", {}).get("qr_ready"),
                    pub.get("network", {}).get("show_wifi_qr"),
                    pub.get("network", {}).get("active_wifi_ssid"),
                    pub.get("network", {}).get("active_wifi_password"),
                )
                yield f"event: config\ndata: {json.dumps(pub)}\n\n"
                yield f"event: status\ndata: {json.dumps(await run_in_threadpool(_status_payload))}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        evt, payload = await asyncio.wait_for(q.get(), timeout=2.0)
                        if evt == "config":
                            last_qr_sig = (
                                payload.get("hotspot", {}).get("effective_ip"),
                                payload.get("hotspot", {}).get("qr_ready"),
                                payload.get("network", {}).get("show_wifi_qr"),
                                payload.get("network", {}).get("active_wifi_ssid"),
                                payload.get("network", {}).get("active_wifi_password"),
                            )
                        if evt == "status":
                            payload = {**payload, "version": APP_VERSION}
                        yield f"event: {evt}\ndata: {json.dumps(payload)}\n\n"
                    except asyncio.TimeoutError:
                        pub = cfg_mgr.get_public()
                        qr_sig = (
                            pub.get("hotspot", {}).get("effective_ip"),
                            pub.get("hotspot", {}).get("qr_ready"),
                            pub.get("network", {}).get("show_wifi_qr"),
                            pub.get("network", {}).get("active_wifi_ssid"),
                            pub.get("network", {}).get("active_wifi_password"),
                        )
                        if qr_sig != last_qr_sig:
                            last_qr_sig = qr_sig
                            yield f"event: config\ndata: {json.dumps(pub)}\n\n"
                        yield f"event: status\ndata: {json.dumps(await run_in_threadpool(_status_payload))}\n\n"
            finally:
                broadcaster.unsubscribe(q)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # ------------------------------------------------------------------ Network / Wi-Fi Mode

    @app.get("/api/network/status")
    def network_status(request: Request) -> JSONResponse:
        require_admin(request)
        return JSONResponse(get_wifi_status(cfg_mgr.get()))

    @app.get("/api/network/scan")
    def network_scan(request: Request) -> JSONResponse:
        require_admin(request)
        requested_at = time.monotonic()
        with scan_lock:
            # Devices that asked while a scan was running share its result.
            finished_at = last_scan["finished_at"]
            if finished_at is None or finished_at < requested_at:
                last_scan["networks"] = scan_wifi_networks()
                last_scan["finished_at"] = time.monotonic()
            networks = last_scan["networks"]
        return JSONResponse({
            "nmcli_available": is_nmcli_available(),
            "networks": networks,
        })

    @app.post("/api/network/apply")
    async def network_apply(request: Request) -> JSONResponse:
        require_admin(request)
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="JSON body must be an object")

        patch: dict[str, Any] = {}
        if isinstance(body.get("network"), dict):
            patch["network"] = body["network"]
        if isinstance(body.get("hotspot"), dict):
            patch["hotspot"] = body["hotspot"]

        check_hotspot_patch(patch)
        new_cfg, _ = cfg_mgr.update(patch)
        broadcaster.publish("config", new_cfg)

        live = is_nmcli_available()
        if live:
            def _switch_later() -> None:
                time.sleep(0.5)
                # One switch at a time: two devices applying together must not fight over wlan0.
                with wifi_switch_lock:
                    apply_network_mode(cfg_mgr.get())
                broadcaster.publish("config", cfg_mgr.get_public())

            threading.Thread(target=_switch_later, name="fpv-wifi-switch", daemon=True).start()

        return JSONResponse({
            "ok": True,
            "applied_live": live,
            "config": new_cfg,
            "message": (
                "Applying Wi-Fi mode on the Pi now…"
                if live
                else "Saved. Live Wi-Fi switching runs on the Raspberry Pi 4B."
            ),
        })

    # ------------------------------------------------------------------ QR Codes

    @app.get("/api/qr/wifi.svg")
    async def qr_wifi_svg() -> Response:
        pub = cfg_mgr.get_public()
        net = pub.get("network", {})
        if not net.get("show_wifi_qr"):
            raise HTTPException(status_code=404, detail="Wi-Fi QR code is only available in hotspot mode")
        hs = pub["hotspot"]
        payload = wifi_qr_payload(
            net.get("active_wifi_ssid") or hs["ssid"],
            net.get("active_wifi_password", hs["password"]),
        )
        svg = generate_qr_svg(payload, fg="#0d1214", bg="#ffffff")
        return Response(content=svg, media_type="image/svg+xml", headers={"Cache-Control": "no-cache"})

    @app.get("/api/qr/viewer.svg")
    async def qr_viewer_svg() -> Response:
        hs = cfg_mgr.get_public()["hotspot"]
        url = viewer_url(hs.get("effective_ip") or hs["ip"], int(hs.get("viewer_port", 8080)))
        svg = generate_qr_svg(url, fg="#0d1214", bg="#ffffff")
        return Response(content=svg, media_type="image/svg+xml", headers={"Cache-Control": "no-cache"})

    @app.get("/api/qr/wifi.png")
    async def qr_wifi_png() -> Response:
        pub = cfg_mgr.get_public()
        net = pub.get("network", {})
        if not net.get("show_wifi_qr"):
            raise HTTPException(status_code=404, detail="Wi-Fi QR code is only available in hotspot mode")
        hs = pub["hotspot"]
        payload = wifi_qr_payload(
            net.get("active_wifi_ssid") or hs["ssid"],
            net.get("active_wifi_password", hs["password"]),
        )
        return Response(content=generate_qr_png_bytes(payload), media_type="image/png")

    @app.get("/api/qr/viewer.png")
    async def qr_viewer_png() -> Response:
        hs = cfg_mgr.get_public()["hotspot"]
        url = viewer_url(hs.get("effective_ip") or hs["ip"], int(hs.get("viewer_port", 8080)))
        return Response(content=generate_qr_png_bytes(url), media_type="image/png")

    # ------------------------------------------------------------------ Asset uploads (logo / custom frame)

    async def _save_asset(
        upload: UploadFile,
        kind: str,
        allowed_ext: set[str],
        max_bytes: int,
    ) -> str:
        raw_name = upload.filename or f"{kind}.png"
        ext = Path(raw_name).suffix.lower()
        if ext not in allowed_ext:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported file type '{ext}'. Allowed: {', '.join(sorted(allowed_ext))}",
            )
        data = await upload.read(max_bytes + 1)
        if not data:
            raise HTTPException(status_code=400, detail="Uploaded file is empty")
        if len(data) > max_bytes:
            raise HTTPException(status_code=413, detail=f"File exceeds {max_bytes // (1024 * 1024)} MB limit")

        filename = f"{kind}_{int(time.time())}_{secrets.token_hex(4)}{ext}"
        target = cfg_mgr.asset_path(filename)
        if target is None:
            raise HTTPException(status_code=400, detail="Invalid filename")
        target.write_bytes(data)
        return filename

    def _delete_old_asset(filename: str) -> None:
        if not filename:
            return
        old_path = cfg_mgr.asset_path(filename)
        if old_path and old_path.exists():
            try:
                old_path.unlink()
            except OSError:
                pass

    @app.post("/api/assets/logo")
    async def upload_logo(request: Request, file: UploadFile = File(...)) -> JSONResponse:
        require_admin(request)
        filename = await _save_asset(file, "logo", ALLOWED_LOGO_EXT, MAX_LOGO_BYTES)
        old_name = cfg_mgr.get()["overlay"].get("logo_filename", "")
        new_cfg, ingest_changed = cfg_mgr.update({"overlay": {"logo_filename": filename}})
        if old_name and old_name != filename:
            _delete_old_asset(old_name)
        broadcaster.publish("config", new_cfg)
        if ingest_changed and start_ingest:
            await run_in_threadpool(ingest.restart)
        return JSONResponse({"filename": filename, "url": f"/assets/{filename}", "config": new_cfg})

    @app.delete("/api/assets/logo")
    async def delete_logo(request: Request) -> JSONResponse:
        require_admin(request)
        old_name = cfg_mgr.get()["overlay"].get("logo_filename", "")
        new_cfg, ingest_changed = cfg_mgr.update({"overlay": {"logo_filename": ""}})
        _delete_old_asset(old_name)
        broadcaster.publish("config", new_cfg)
        if ingest_changed and start_ingest:
            await run_in_threadpool(ingest.restart)
        return JSONResponse({"ok": True, "config": new_cfg})

    @app.post("/api/assets/frame")
    async def upload_frame(request: Request, file: UploadFile = File(...)) -> JSONResponse:
        require_admin(request)
        filename = await _save_asset(file, "frame", ALLOWED_FRAME_EXT, MAX_FRAME_BYTES)
        old_name = cfg_mgr.get()["overlay"].get("frame_filename", "")
        new_cfg, ingest_changed = cfg_mgr.update(
            {"overlay": {"frame_filename": filename, "frame_style": "custom"}}
        )
        if old_name and old_name != filename:
            _delete_old_asset(old_name)
        broadcaster.publish("config", new_cfg)
        if ingest_changed and start_ingest:
            await run_in_threadpool(ingest.restart)
        return JSONResponse({"filename": filename, "url": f"/assets/{filename}", "config": new_cfg})

    @app.delete("/api/assets/frame")
    async def delete_frame(request: Request) -> JSONResponse:
        require_admin(request)
        old_name = cfg_mgr.get()["overlay"].get("frame_filename", "")
        cur_style = cfg_mgr.get()["overlay"].get("frame_style", "corners")
        patch: dict[str, Any] = {"overlay": {"frame_filename": ""}}
        if cur_style == "custom":
            patch["overlay"]["frame_style"] = "corners"
        new_cfg, ingest_changed = cfg_mgr.update(patch)
        _delete_old_asset(old_name)
        broadcaster.publish("config", new_cfg)
        if ingest_changed and start_ingest:
            await run_in_threadpool(ingest.restart)
        return JSONResponse({"ok": True, "config": new_cfg})

    @app.get("/assets/{filename}")
    def serve_asset(filename: str) -> Response:
        if not is_safe_filename(filename):
            raise HTTPException(status_code=400, detail="Invalid asset name")
        path = cfg_mgr.asset_path(filename)
        if path is None:
            raise HTTPException(status_code=404, detail="Asset not found")
        # Read it in one go: another device may replace the logo or frame, which deletes this file.
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise HTTPException(status_code=404, detail="Asset not found") from exc
        return Response(
            content=data,
            media_type=mimetypes.guess_type(filename)[0] or "application/octet-stream",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    # ------------------------------------------------------------------ WebRTC WHEP proxy

    @app.post("/api/whep")
    async def proxy_whep(request: Request) -> Response:
        """Proxy WebRTC WHEP SDP exchange to local MediaMTX to avoid CORS on phones."""
        port = int(cfg_mgr.get()["stream"].get("mediamtx_webrtc_port", 8889))
        sdp_offer = await request.body()
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.post(
                    f"http://127.0.0.1:{port}/live/whep",
                    content=sdp_offer,
                    headers={"Content-Type": "application/sdp"},
                )
        except httpx.RequestError as exc:
            raise HTTPException(status_code=502, detail=f"MediaMTX WebRTC unavailable: {exc}") from exc

        headers: dict[str, str] = {}
        if "location" in resp.headers:
            headers["Location"] = resp.headers["location"]
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type", "application/sdp"),
            headers=headers,
        )

    # ------------------------------------------------------------------ HLS proxy (iPhone native fullscreen)

    @app.get("/hls/{path:path}")
    async def proxy_hls(path: str, request: Request) -> Response:
        """Proxy MediaMTX HLS to same origin so iPhone Chrome/Safari can open native fullscreen."""
        hls_port = int(cfg_mgr.get()["stream"].get("mediamtx_hls_port", 8888))
        qs = f"?{request.url.query}" if request.url.query else ""
        target = f"http://127.0.0.1:{hls_port}/live/{path}{qs}"
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(target)
        except httpx.RequestError as exc:
            raise HTTPException(status_code=502, detail=f"MediaMTX HLS unavailable: {exc}") from exc
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type", "application/octet-stream"),
            headers={"Cache-Control": "no-cache"},
        )

    return app


app = create_app()


def main() -> None:
    parser = argparse.ArgumentParser(description="FPVFeedShare streaming hub server")
    parser.add_argument("--host", default="0.0.0.0", help="Bind host (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8080, help="Bind port (default: 8080)")
    parser.add_argument("--log-level", default="info", help="Log level")
    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    uvicorn.run(
        "src.server:app",
        host=args.host,
        port=args.port,
        log_level=args.log_level,
        # Open pages keep an endless event stream, which would otherwise block a restart.
        timeout_graceful_shutdown=SHUTDOWN_GRACE_SECONDS,
    )


if __name__ == "__main__":
    main()
