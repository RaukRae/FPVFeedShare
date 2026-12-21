# FPVFeedShare

Turn a **Raspberry Pi 4B** into a plug-and-play **DJI Goggles 2 (HaloOS)** live-streaming hub for friends and gatherings.

- **Auto-starts on power-up** (hotspot + streaming server + HDMI kiosk)
- **Dual goggles input**: **Direct USB (Fast USB Video)** and **Wi-Fi RTSP** (auto-discovers goggles on the Pi's hotspot; USB takes priority when plugged in)
- **Two broadcast modes**:
  - **Friends HQ (Up to 4)**: direct 1080p50 H.264 pass-through (lowest latency, minimal CPU)
  - **Gathering (10+ Viewers)**: 720p30 ~2.2 Mb/s hardware-encoded (`h264_v4l2m2m` on Pi 4B) so crowds can watch smoothly over Wi-Fi
- **HDMI output with on-screen QR codes**: plug a monitor/TV into micro-HDMI; attendees scan **1. Join Wi-Fi** and **2. Watch Live** straight off the screen
- **Custom graphics overlay**: upload your pilot logo, set pilot name/subtitle/accent color, pick a built-in frame (`Corners`, `Racing`, `Cinema`) or upload a custom transparent 16:9 PNG frame — updates live on HDMI and every phone without interrupting the stream

---

## Hardware Checklist

- Raspberry Pi 4B (2 GB+ RAM recommended) with Raspberry Pi OS Bookworm (64-bit)
- 5 V / 3 A USB-C power bank (or clean 5 V BEC)
- **USB-A → USB-C data cable** (for Fast USB Video — using USB-A on the Pi ensures the Pi stays the USB host)
- Micro-HDMI → HDMI cable (optional, for a gathering monitor/TV)
- DJI Goggles 2 running **HaloOS**

---

## Option 1: Install Using the Ready-Made Image (Recommended)

Flash a pre-configured `.img.xz` image directly to a microSD card — no SSH or terminal setup required.

> **Warning:** Flashing erases everything on the microSD card. Back up anything important first.

### 1. Download (or Build) the Image
- Push this repository to GitHub and either:
  - Open **Actions → Build Raspberry Pi Image → Run workflow** and download the generated `fpvfeedshare-<version>-arm64.img.xz` artifact, **or**
  - Push a version tag (e.g. `git tag v1.0.0 && git push origin v1.0.0`) to build and publish it automatically under **Releases**.
- You do **not** need to unpack the `.img.xz` file.
- *(On Linux with `qemu-user-static`, you can also build it locally with `sudo bash pi/image-builder/build-image.sh 1.0.0`.)*

### 2. Flash
- **Raspberry Pi Imager**: Choose **Raspberry Pi 4** as the device → **Operating System: Use custom** → select the `.img.xz` file → pick your SD card → **Write**.
- **balenaEtcher**: Choose **Flash from file** → select the `.img.xz` file → pick your SD card → **Flash**.

### 3. Boot
Insert the SD card into the Pi 4B, connect your goggles and optional micro-HDMI screen, and plug in power.
- **Hotspot**: `FPV-Live` (default password: `fpv12345`, IP `10.42.0.1`)
- **SSH (optional)**: `ssh pi@10.42.0.1` (default password: `fpv12345`)
- **Friends Viewer**: `http://10.42.0.1:8080/`
- **HDMI Kiosk**: `http://10.42.0.1:8080/hdmi` (opens automatically on the Pi's HDMI screen)
- **Pilot Admin**: `http://10.42.0.1:8080/admin`

---

## Option 2: Install Script on Existing Raspberry Pi OS

Copy this folder onto the Pi and run:

```bash
sudo bash pi/install.sh
sudo reboot
```

You can customize the hotspot name and password before running the installer:

```bash
sudo FPV_SSID="MyDrone-Live" FPV_PASS="flyhigh99" bash pi/install.sh
```

After reboot:
- **Hotspot**: `FPV-Live` (default password: `fpv12345`, IP `10.42.0.1`)
- **Friends Viewer**: `http://10.42.0.1:8080/`
- **HDMI Kiosk**: `http://10.42.0.1:8080/hdmi` (opens automatically on the Pi's HDMI screen)
- **Pilot Admin**: `http://10.42.0.1:8080/admin`

---

## DJI Goggles 2 (HaloOS) Setup

### Option A — Direct USB Cable (Best for Gatherings & Reliability)
1. On the goggles: **HaloOS › USB Mode › Stock USB + ADB**, then enable **Fast USB video** (or **Screen sharing** to mirror menus/analog/bench feed).
2. Plug a **USB-A → USB-C data cable** from the Pi's USB-A port into the goggles' USB-C port.
3. The Pi detects the goggles automatically, starts the HaloOS H.264 encoder, and begins broadcasting within seconds.

### Option B — Wi-Fi RTSP (Wireless)
1. On the goggles: **HaloOS › Network › WiFi**, join the Pi's hotspot (`FPV-Live`).
2. Switch on **RTSP stream** and pick **RTSP quality** (`10–15 Mb/s` for 2.4 GHz, `20–30 Mb/s` for 5 GHz).
3. The Pi spots the goggles automatically from its DHCP/ARP table and pulls `rtsp://<goggles-ip>/live` over TCP.

---

## Using the Admin Panel (`/admin`)

Open `http://10.42.0.1:8080/admin` on your phone to control everything live:

- **Broadcast Mode**: tap **Friends HQ (Up to 4)** or **Gathering (10+ Viewers)**.
- **Goggles Input**: **Auto**, **Direct USB Only**, or **Wi-Fi RTSP Only**, plus USB bitrate (`10–50 Mb/s`), OSD toggle, and Screen Sharing toggle.
- **HDMI Display & QR Codes**: toggle the on-screen QR HUD on/off and choose its corner.
- **Pi Wi-Fi Mode**: switch the Raspberry Pi 4B between **Create Hotspot** (standalone flying-field AP) and **Join Existing Wi-Fi** (scan & join a home/venue router or phone hotspot, with optional auto-fallback back to the hotspot if that Wi-Fi isn't available). The HDMI QR codes update automatically to match the active network and IP.
- **Admin Password**: optionally lock `/admin` so viewers on the Wi-Fi can only watch the stream.
- **Custom Graphics Overlay**:
  - Pilot/Team name, subtitle, accent color
  - Logo upload (PNG/SVG/WebP/JPG), position, and size
  - Frame preset (`None`, `FPV Corners`, `Racing Border`, `Cinema Bars`, or **Custom Frame PNG**)
  - Optional RTSP burn-in toggle if you want the logo/frame baked directly into the transcoded Gathering stream

---

## Running & Testing Locally (Windows / Mac / Linux)

You can preview the Viewer, HDMI QR screen, and Admin UI on any computer without a Pi:

```bash
pip install -r requirements.txt
python -m src.server --host 127.0.0.1 --port 8080
```

Then open:
- `http://127.0.0.1:8080/admin` — toggle **Demo Test Pattern**, upload a logo, customize frames
- `http://127.0.0.1:8080/hdmi` — preview the HDMI screen with live QR codes and overlays
- `http://127.0.0.1:8080/` — preview the phone viewer
