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
  network-manager dnsmasq-base \
  chromium cage

echo "==> Syncing FPVFeedShare to $INSTALL_DIR..."
mkdir -p "$INSTALL_DIR"
cp -a "$REPO_DIR/." "$INSTALL_DIR/"
chmod +x "$INSTALL_DIR/pi/setup-hotspot.sh" "$INSTALL_DIR/pi/start-hdmi-kiosk.sh"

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

echo "==> Configuring Wi-Fi hotspot..."
bash "$INSTALL_DIR/pi/setup-hotspot.sh"

echo "==> Installing and enabling systemd services..."
cp "$INSTALL_DIR/pi/systemd/fpvfeed-wifi.service" /etc/systemd/system/
cp "$INSTALL_DIR/pi/systemd/fpvfeed-mediamtx.service" /etc/systemd/system/
cp "$INSTALL_DIR/pi/systemd/fpvfeed-server.service" /etc/systemd/system/
cp "$INSTALL_DIR/pi/systemd/fpvfeed-hdmi.service" /etc/systemd/system/

# Update HDMI service user if 'pi' does not exist
RUN_USER="${SUDO_USER:-pi}"
if id "$RUN_USER" >/dev/null 2>&1; then
  sed -i "s/^User=.*/User=${RUN_USER}/" /etc/systemd/system/fpvfeed-hdmi.service
  RUN_UID="$(id -u "$RUN_USER")"
  sed -i "s|^Environment=XDG_RUNTIME_DIR=.*|Environment=XDG_RUNTIME_DIR=/run/user/${RUN_UID}|" /etc/systemd/system/fpvfeed-hdmi.service
  chown -R "$RUN_USER:$RUN_USER" "$INSTALL_DIR"
fi

systemctl daemon-reload
systemctl enable fpvfeed-wifi.service fpvfeed-mediamtx.service fpvfeed-server.service fpvfeed-hdmi.service
systemctl restart fpvfeed-mediamtx.service fpvfeed-server.service

echo ""
echo "=========================================================="
echo "FPVFeedShare installed!"
echo "  Wi-Fi Hotspot : ${FPV_SSID:-FPV-Live}  (password: ${FPV_PASS:-fpv12345})"
echo "  Viewer URL    : http://10.42.0.1:8080/"
echo "  HDMI Kiosk    : http://10.42.0.1:8080/hdmi"
echo "  Pilot Admin   : http://10.42.0.1:8080/admin"
echo "Reboot the Pi to start the HDMI kiosk automatically."
echo "=========================================================="
