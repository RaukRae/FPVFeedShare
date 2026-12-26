#!/usr/bin/env bash
# One-command idempotent installer for FPVFeedShare on Raspberry Pi 4B (Bookworm 64-bit).
set -euo pipefail

INSTALL_DIR="/opt/fpvfeedshare"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
MEDIAMTX_VER="${MEDIAMTX_VER:-v1.11.3}"

if [[ "$EUID" -ne 0 ]]; then
  echo "Please run with sudo: sudo bash pi/install.sh" >&2
  exit 1
fi

echo "==> Installing system packages..."
apt-get update
apt-get install -y \
  python3 python3-venv python3-pip \
  ffmpeg libusb-1.0-0 curl tar \
  network-manager dnsmasq-base dnsmasq hostapd iptables iw rfkill \
  i2c-tools python3-libgpiod gpiod \
  chromium cage

echo "==> Syncing FPVFeedShare to $INSTALL_DIR..."
mkdir -p "$INSTALL_DIR"
cp -a "$REPO_DIR/." "$INSTALL_DIR/"
chmod +x "$INSTALL_DIR/pi/setup-hotspot.sh" "$INSTALL_DIR/pi/start-hdmi-kiosk.sh" "$INSTALL_DIR/pi/apply-update.sh"

echo "==> Saving hotspot settings..."
# Stores FPV_SSID/FPV_PASS in data/config.json, which fpvfeed-wifi.service applies on every boot.
# Settings already changed in the admin page win, so use whatever is saved from here on.
HOTSPOT_SETTINGS="$(cd "$INSTALL_DIR" && python3 -m src.seed_hotspot)"
mapfile -t HOTSPOT_LINES <<< "$HOTSPOT_SETTINGS"
export FPV_SSID="${HOTSPOT_LINES[0]}"
export FPV_PASS="${HOTSPOT_LINES[1]:-}"

echo "==> Creating Python virtual environment..."
python3 -m venv "$INSTALL_DIR/.venv"
"$INSTALL_DIR/.venv/bin/pip" install --upgrade pip
"$INSTALL_DIR/.venv/bin/pip" install -r "$INSTALL_DIR/requirements.txt"

echo "==> Installing MediaMTX ($MEDIAMTX_VER)..."
ARCH="$(uname -m)"
if [[ "$ARCH" == "aarch64" ]]; then
  MTX_ARCH="linux_arm64v8"
else
  MTX_ARCH="linux_armv7"
fi
TMP_DIR="$(mktemp -d)"
curl -fsSL "https://github.com/bluenviron/mediamtx/releases/download/${MEDIAMTX_VER}/mediamtx_${MEDIAMTX_VER}_${MTX_ARCH}.tar.gz" -o "$TMP_DIR/mediamtx.tar.gz"
tar -xzf "$TMP_DIR/mediamtx.tar.gz" -C "$TMP_DIR" mediamtx
install -m 0755 "$TMP_DIR/mediamtx" /usr/local/bin/mediamtx
rm -rf "$TMP_DIR"

echo "==> Installing DJI/HaloOS udev rule..."
cp "$INSTALL_DIR/pi/udev/99-dji-halo.rules" /etc/udev/rules.d/99-dji-halo.rules
udevadm control --reload-rules
udevadm trigger

echo "==> Disabling stock hostapd/dnsmasq services (managed by FPVFeedShare)..."
systemctl stop hostapd dnsmasq 2>/dev/null || true
systemctl disable hostapd dnsmasq 2>/dev/null || true
systemctl mask hostapd 2>/dev/null || true

echo "==> Configuring Wi-Fi hotspot..."
bash "$INSTALL_DIR/pi/setup-hotspot.sh"

echo "==> Enabling I2C & UART for Argon ONE power button/fan..."
echo "i2c-dev" > /etc/modules-load.d/fpvfeed-i2c.conf
CFG_TXT="/boot/firmware/config.txt"
[[ -f "$CFG_TXT" ]] || CFG_TXT="/boot/config.txt"
if [[ -f "$CFG_TXT" ]]; then
  grep -q "^dtparam=i2c_arm=on" "$CFG_TXT" || echo "dtparam=i2c_arm=on" >> "$CFG_TXT"
  grep -q "^enable_uart=1" "$CFG_TXT" || echo "enable_uart=1" >> "$CFG_TXT"
fi

echo "==> Installing and enabling systemd services..."
cp "$INSTALL_DIR/pi/systemd/fpvfeed-wifi.service" /etc/systemd/system/
cp "$INSTALL_DIR/pi/systemd/fpvfeed-mediamtx.service" /etc/systemd/system/
cp "$INSTALL_DIR/pi/systemd/fpvfeed-server.service" /etc/systemd/system/
cp "$INSTALL_DIR/pi/systemd/fpvfeed-hdmi.service" /etc/systemd/system/
cp "$INSTALL_DIR/pi/systemd/fpvfeed-argon.service" /etc/systemd/system/
install -D -m 0755 "$INSTALL_DIR/pi/argon-poweroff.sh" /lib/systemd/system-shutdown/fpvfeed-argon-poweroff
chmod +x "$INSTALL_DIR/pi/argon_daemon.py" "$INSTALL_DIR/pi/argon-poweroff.sh"

# Update HDMI service user if 'pi' does not exist
RUN_USER="${SUDO_USER:-pi}"
if id "$RUN_USER" >/dev/null 2>&1; then
  sed -i "s/^User=.*/User=${RUN_USER}/" /etc/systemd/system/fpvfeed-hdmi.service
  mkdir -p /var/lib/systemd/linger
  touch "/var/lib/systemd/linger/${RUN_USER}"
  chown -R "$RUN_USER:$RUN_USER" "$INSTALL_DIR"
fi

# Create the setup code before the server starts, so both use the same one.
SETUP_CODE="$(cd "$INSTALL_DIR" && .venv/bin/python -c 'from src.config import ConfigManager
m = ConfigManager(); m.ensure_setup_code(); print(m.get_setup_code())')"

systemctl daemon-reload
systemctl enable fpvfeed-wifi.service fpvfeed-mediamtx.service fpvfeed-server.service fpvfeed-hdmi.service fpvfeed-argon.service
systemctl restart fpvfeed-mediamtx.service fpvfeed-server.service

echo ""
echo "=========================================================="
echo "FPVFeedShare installed!"
echo "  Wi-Fi Hotspot : ${FPV_SSID:-FPV-Live}  (password: ${FPV_PASS:-fpv12345})"
echo "  Viewer URL    : http://10.42.0.1:8080/"
echo "  HDMI Kiosk    : http://10.42.0.1:8080/hdmi"
echo "  Pilot Admin   : http://10.42.0.1:8080/admin"
if [[ -n "$SETUP_CODE" ]]; then
  echo "  Setup code    : $SETUP_CODE  (enter it in Pilot Admin to choose your admin password)"
fi
echo "Reboot the Pi to start the HDMI kiosk automatically."
echo "=========================================================="
