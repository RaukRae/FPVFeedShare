# FPVFeedShare

Turn a **Raspberry Pi 4B** into a plug-and-play **DJI Goggles 2 (HaloOS)** live-streaming hub for friends and gatherings.

- **Auto-starts on power-up** (Wi-Fi hotspot or existing Wi-Fi + streaming server + HDMI kiosk)
- **Dual goggles input**: **Direct USB (Fast USB Video)** and **Wi-Fi RTSP** (auto-discovers goggles on the Pi's hotspot; USB takes priority when plugged in)
- **Two broadcast modes**:
  - **Friends HQ (Up to 4)**: direct 1080p50 H.264 pass-through (lowest latency, minimal CPU)
  - **Gathering (10+ Viewers)**: 720p30 ~2.2 Mb/s hardware-encoded (`h264_v4l2m2m` on Pi 4B) so crowds can watch smoothly over Wi-Fi
- **HDMI output with on-screen QR codes**: plug a monitor/TV into micro-HDMI; attendees scan **1. Join Wi-Fi** and **2. Watch Live** straight off the screen (QR codes stay hidden until the IP is ready and update automatically)
- **Custom graphics overlay**: upload your pilot logo, set pilot name/subtitle/accent color, pick a built-in frame (`Corners`, `Racing`, `Cinema`) or upload a custom transparent 16:9 PNG frame — updates live on HDMI and every phone without interrupting the stream
- **Protected admin panel**: viewers on the Wi-Fi can only watch; `/admin` needs your own password

---

## Hardware Checklist

- Raspberry Pi 4B (2 GB+ RAM recommended) and a 16 GB+ microSD card
- 5 V / 3 A USB-C power bank (or clean 5 V BEC)
- **USB-A → USB-C data cable** (for Fast USB Video — using USB-A on the Pi ensures the Pi stays the USB host)
- Micro-HDMI → HDMI cable (optional, for a gathering monitor/TV)
- DJI Goggles 2 running **HaloOS**

---

## Option 1: Install Using the Ready-Made Image (Recommended)

Flash the pre-configured image straight to a microSD card — no SSH or terminal setup required.

> **Warning:** Flashing erases everything on the microSD card. Back up anything important first.

### 1. Download
Download the latest **`fpvfeedshare-<version>-arm64.img.xz`** from the [**Releases page**](https://github.com/RaukRae/FPVFeedShare/releases). Do **not** unpack the `.img.xz` file.

### 2. Flash
- **Raspberry Pi Imager**: Choose **Raspberry Pi 4** as the device → **Operating System: Use custom** → select the `.img.xz` file → pick your microSD card → **Write**. *(Skip OS customization when prompted — everything is already configured.)*
- **balenaEtcher**: Choose **Flash from file** → select the `.img.xz` file → pick your microSD card → **Flash**.

### 3. Boot
Insert the microSD card into the Pi 4B, connect your goggles and optional micro-HDMI screen, and plug in power.
- **Hotspot**: `FPV-Live` (default password: `fpv12345`, IP `10.42.0.1`)
- **Friends Viewer**: `http://10.42.0.1:8080/`
- **HDMI Kiosk**: `http://10.42.0.1:8080/hdmi` *(opens automatically on the Pi's HDMI screen)*
- **Pilot Admin**: `http://10.42.0.1:8080/admin`

### 4. Choose your admin password
Do this before you share the Wi-Fi with guests. Until it is done, the HDMI screen shows the setup code instead of the guest QR codes.

1. Find the Pi's one-time **setup code**:
   - **With a screen**: it is shown on the HDMI screen.
   - **Without a screen**: give the Pi about 3 minutes for its first boot, unplug it, and put the microSD card in a computer. The code is in `fpvfeed-setup-code.txt` on the small boot drive that appears. Put the card back and start the Pi.
2. Join the hotspot, open `http://10.42.0.1:8080/admin`, and enter the code and a new admin password (at least 8 characters, different from the Wi-Fi password).

### SSH (optional)
SSH password login is off in the ready-made image. To use SSH, set a separate password under **SSH Password** in `/admin`, then connect with `ssh pi@10.42.0.1`.

---

## Option 2: Install Script on Existing Raspberry Pi OS

On a Raspberry Pi 4B already running **Raspberry Pi OS (64-bit, Bookworm)**, clone or copy this folder and run:

```bash
sudo bash pi/install.sh
sudo reboot
```

You can customize the hotspot name and password before running the installer:

```bash
sudo FPV_SSID="MyDrone-Live" FPV_PASS="flyhigh99" bash pi/install.sh
```

The password must be 8 to 63 characters. Both values are saved and survive reboots. Running the installer again never replaces a name or password you have already customized; change those in the admin panel.

The installer prints your one-time setup code at the end. Use it to [choose your admin password](#4-choose-your-admin-password).

---

## Updating an Existing Pi

1. Download **`fpvfeedshare-<version>-update.tar.gz`** from the [**Releases page**](https://github.com/RaukRae/FPVFeedShare/releases). Do not unpack the file.
2. Open `/admin`, go to **System Power & Updates**, tap **Upload Update** and pick the file.
3. Keep the page open. It says whether the update succeeded or failed, and why.
4. Reload the page and sign in again.

**Version 1.0.19 or older:** the page does not report the result. Wait two minutes, then reload it and check the version number at the top.

From version 1.0.20, GitHub's **Code › Download ZIP** also works. Older versions cannot read that ZIP.

Your settings are kept. Two things change if your Pi still uses the old defaults:

- **No admin password yet**: `/admin` asks for the setup code once, as in [Choose your admin password](#4-choose-your-admin-password). If you already set an admin password, it keeps working.
- **SSH password still `fpv12345`**: that password stops working, because every guest could know it. Set a new one under **SSH Password** in `/admin`. SSH keys and any other password keep working.

### Forgot the admin password?
Put the microSD card in a computer and create an empty file named `fpvfeed-reset-admin.txt` on the boot drive. On the next start, the Pi removes the old password and creates a new setup code.

---

## DJI Goggles 2 (HaloOS) Setup

### Option A — Direct USB Cable (Best for Gatherings & Reliability)
1. On the goggles: **HaloOS › USB Mode › Stock USB + ADB**, then enable **Fast USB video** (or **Screen sharing** to mirror menus/analog/bench feed).
2. Plug a **USB-A → USB-C data cable** from the Pi's USB-A port into the goggles' USB-C port.
3. The Pi detects the goggles automatically, starts the HaloOS H.264 encoder, and begins broadcasting within seconds.

### Option B — Wi-Fi RTSP (Wireless)
1. On the goggles: **HaloOS › Network › WiFi**, join the Pi's hotspot (`FPV-Live`).
2. Switch on **RTSP stream** and pick **RTSP quality** (`10–15 Mb/s` for 2.4 GHz, `20–30 Mb/s` for 5 GHz).
3. The Pi spots the goggles automatically from its DHCP/ARP table and pulls `rtsp://<goggles-ip>:8554/live` over TCP.

---

## Using the Admin Panel (`/admin`)

Open `http://10.42.0.1:8080/admin` on your phone to control everything live:

- **Broadcast Mode**: tap **Friends HQ (Up to 4)** or **Gathering (10+ Viewers)**.
- **Goggles Input**: **Auto**, **Direct USB Only**, or **Wi-Fi RTSP Only**, plus USB bitrate (`10–50 Mb/s`), OSD toggle, and Screen Sharing toggle.
- **HDMI Display & QR Codes**: toggle the on-screen QR HUD on/off and choose its corner.
- **Pi Wi-Fi Mode**: switch the Raspberry Pi 4B between **Create Hotspot** (standalone flying-field AP) and **Join Existing Wi-Fi** (scan & join a home/venue router or phone hotspot, with optional auto-fallback back to the hotspot if that Wi-Fi isn't available). Both HDMI QR codes update automatically to match the active network and IP.
- **Admin Password**: change the password that keeps viewers on the Wi-Fi out of `/admin`.
- **SSH Password**: set a separate password if you want to log in to the Pi over SSH.
- **Case Fan**: see whether an Argon ONE case fan is connected and running, and test it. The fan also runs at full speed for about 3 seconds when the Pi starts.
- **Custom Graphics Overlay**:
  - Pilot/Team name, subtitle, accent color
  - Logo upload (PNG/SVG/WebP/JPG), position, and size
  - Frame preset (`None`, `FPV Corners`, `Racing Border`, `Cinema Bars`, or **Custom Frame PNG**)
  - Optional RTSP burn-in toggle if you want the logo/frame baked directly into the transcoded Gathering stream

---
