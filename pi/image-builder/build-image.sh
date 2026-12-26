#!/usr/bin/env bash
# Builds a ready-to-flash Raspberry Pi 4B .img.xz image with FPVFeedShare preinstalled.
# Intended to run on Linux (Ubuntu/Debian) or in GitHub Actions with qemu-user-static.
#
# Usage:
#   sudo bash pi/image-builder/build-image.sh [version]
# Output:
#   dist/fpvfeedshare-<version>-arm64.img.xz
#   dist/fpvfeedshare-<version>-arm64.img.xz.sha256
set -euo pipefail

VERSION="${1:-dev}"
MEDIAMTX_VER="${MEDIAMTX_VER:-v1.11.3}"
BASE_IMAGE_URL="${BASE_IMAGE_URL:-https://downloads.raspberrypi.com/raspios_lite_arm64_latest}"
DEFAULT_USER="${DEFAULT_USER:-pi}"
# Optional SSH password for private builds. Empty (the default) ships with SSH password login off;
# the owner sets a password in /admin.
DEFAULT_PASS="${DEFAULT_PASS:-}"
DEFAULT_HOSTNAME="${DEFAULT_HOSTNAME:-fpvpi}"
WIFI_REGDOM="${WIFI_REGDOM:-US}"
EXPAND_MB="${EXPAND_MB:-2560}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"
DIST_DIR="$REPO_DIR/dist"
WORK_DIR="$(mktemp -d -t fpvfeed-img-XXXXXX)"
MOUNT_DIR="$WORK_DIR/mnt"
IMG_PATH="$WORK_DIR/fpvfeedshare-${VERSION}-arm64.img"
OUT_XZ="$DIST_DIR/fpvfeedshare-${VERSION}-arm64.img.xz"
LOOP_DEV=""

if [[ "$EUID" -ne 0 ]]; then
  echo "Please run as root: sudo bash pi/image-builder/build-image.sh [version]" >&2
  exit 1
fi

for tool in curl xz parted e2fsck resize2fs losetup mount umount chroot tar sha256sum; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "ERROR: Required tool '$tool' is missing." >&2
    exit 1
  fi
done

COPIED_QEMU=0
HOST_ARCH="$(uname -m)"
if [[ "$HOST_ARCH" != "aarch64" ]]; then
  if [[ -x /usr/bin/qemu-aarch64-static ]]; then
    echo "Using qemu-aarch64-static for ARM64 chroot."
  elif [[ -e /proc/sys/fs/binfmt_misc/qemu-aarch64 ]] && grep -q "flags:.*F" /proc/sys/fs/binfmt_misc/qemu-aarch64 2>/dev/null; then
    echo "Using binfmt_misc (F flag) qemu-aarch64 for ARM64 chroot."
  elif [[ -x /usr/bin/qemu-aarch64 ]]; then
    echo "Using /usr/bin/qemu-aarch64 for ARM64 chroot."
  else
    echo "ERROR: No ARM64 QEMU emulator found (install qemu-user-binfmt or qemu-user-static)." >&2
    exit 1
  fi
fi

cleanup() {
  set +e
  echo "==> Cleaning up mounts and loop device..."
  for mp in "$MOUNT_DIR/dev/pts" "$MOUNT_DIR/dev" "$MOUNT_DIR/proc" "$MOUNT_DIR/sys" "$MOUNT_DIR/boot/firmware" "$MOUNT_DIR/boot"; do
    if mountpoint -q "$mp" 2>/dev/null; then
      umount -lf "$mp" 2>/dev/null || true
    fi
  done
  if mountpoint -q "$MOUNT_DIR" 2>/dev/null; then
    umount -lf "$MOUNT_DIR" 2>/dev/null || true
  fi
  if [[ -n "$LOOP_DEV" ]]; then
    losetup -d "$LOOP_DEV" 2>/dev/null || true
  fi
  rm -rf "$WORK_DIR"
}
trap cleanup EXIT

mkdir -p "$DIST_DIR" "$MOUNT_DIR"

echo "==> Downloading Raspberry Pi OS Lite (64-bit)..."
curl -fL --retry 3 -o "$WORK_DIR/base.img.xz" "$BASE_IMAGE_URL"

echo "==> Decompressing base image..."
xz -d -c "$WORK_DIR/base.img.xz" > "$IMG_PATH"
rm -f "$WORK_DIR/base.img.xz"

echo "==> Expanding image by +${EXPAND_MB}M..."
truncate -s "+${EXPAND_MB}M" "$IMG_PATH"
parted --script "$IMG_PATH" resizepart 2 100%

LOOP_DEV="$(losetup -Pf --show "$IMG_PATH")"
partprobe "$LOOP_DEV" 2>/dev/null || true
sleep 1

BOOT_PART="${LOOP_DEV}p1"
ROOT_PART="${LOOP_DEV}p2"

echo "==> Growing root filesystem..."
e2fsck -f -y "$ROOT_PART" || true
resize2fs "$ROOT_PART"

echo "==> Mounting image partitions..."
mount "$ROOT_PART" "$MOUNT_DIR"
BOOT_MP="$MOUNT_DIR/boot/firmware"
if [[ ! -d "$BOOT_MP" ]]; then
  BOOT_MP="$MOUNT_DIR/boot"
fi
mkdir -p "$BOOT_MP"
mount "$BOOT_PART" "$BOOT_MP"

echo "==> Copying FPVFeedShare into /opt/fpvfeedshare..."
mkdir -p "$MOUNT_DIR/opt/fpvfeedshare"
tar -C "$REPO_DIR" \
  --exclude='.git' \
  --exclude='.tools' \
  --exclude='data' \
  --exclude='dist' \
  --exclude='.venv' \
  --exclude='__pycache__' \
  --exclude='.pytest_cache' \
  -cf - . | tar -C "$MOUNT_DIR/opt/fpvfeedshare" -xf -

echo "==> Preparing ARM64 chroot..."
if [[ "$HOST_ARCH" != "aarch64" && -x /usr/bin/qemu-aarch64-static ]]; then
  cp /usr/bin/qemu-aarch64-static "$MOUNT_DIR/usr/bin/qemu-aarch64-static"
  COPIED_QEMU=1
elif [[ "$HOST_ARCH" != "aarch64" && -x /usr/bin/qemu-aarch64 ]] && ! grep -q "flags:.*F" /proc/sys/fs/binfmt_misc/qemu-aarch64 2>/dev/null; then
  cp /usr/bin/qemu-aarch64 "$MOUNT_DIR/usr/bin/qemu-aarch64"
  COPIED_QEMU=2
fi
mount --bind /dev "$MOUNT_DIR/dev"
mount --bind /dev/pts "$MOUNT_DIR/dev/pts"
mount --bind /proc "$MOUNT_DIR/proc"
mount --bind /sys "$MOUNT_DIR/sys"

# Preserve resolv.conf for apt/curl inside chroot
RESOLV_BACKUP=""
if [[ -e "$MOUNT_DIR/etc/resolv.conf" || -L "$MOUNT_DIR/etc/resolv.conf" ]]; then
  RESOLV_BACKUP="$WORK_DIR/resolv.conf.orig"
  cp -a "$MOUNT_DIR/etc/resolv.conf" "$RESOLV_BACKUP"
  rm -f "$MOUNT_DIR/etc/resolv.conf"
fi
cp /etc/resolv.conf "$MOUNT_DIR/etc/resolv.conf"

# Enable SSH and set Wi-Fi regulatory domain on boot partition
touch "$BOOT_MP/ssh"
if [[ -f "$BOOT_MP/cmdline.txt" ]] && ! grep -q "cfg80211.ieee80211_regdom=" "$BOOT_MP/cmdline.txt"; then
  sed -i "s/\$/ cfg80211.ieee80211_regdom=${WIFI_REGDOM}/" "$BOOT_MP/cmdline.txt"
fi

echo "==> Running installation inside ARM64 chroot..."
chroot "$MOUNT_DIR" /usr/bin/env \
  DEBIAN_FRONTEND=noninteractive \
  MEDIAMTX_VER="$MEDIAMTX_VER" \
  DEFAULT_USER="$DEFAULT_USER" \
  DEFAULT_PASS="$DEFAULT_PASS" \
  DEFAULT_HOSTNAME="$DEFAULT_HOSTNAME" \
  WIFI_REGDOM="$WIFI_REGDOM" \
  /bin/bash -euo pipefail -c '
  echo "$DEFAULT_HOSTNAME" > /etc/hostname
  if ! grep -q "$DEFAULT_HOSTNAME" /etc/hosts; then
    echo "127.0.1.1 $DEFAULT_HOSTNAME" >> /etc/hosts
  fi

  # Create or unlock default user (Pi OS Lite pre-creates pi with /usr/sbin/nologin)
  if ! id "$DEFAULT_USER" >/dev/null 2>&1; then
    useradd -m -s /bin/bash "$DEFAULT_USER"
  fi
  usermod -s /bin/bash "$DEFAULT_USER"
  if [[ -n "$DEFAULT_PASS" ]]; then
    echo "${DEFAULT_USER}:${DEFAULT_PASS}" | chpasswd
  else
    # No password matches "*". SSH keys still work.
    usermod -p "*" "$DEFAULT_USER"
  fi
  mkdir -p "/home/${DEFAULT_USER}"
  chown "${DEFAULT_USER}:${DEFAULT_USER}" "/home/${DEFAULT_USER}"
  usermod -aG sudo,video,render,plugdev,input,netdev "$DEFAULT_USER" 2>/dev/null || true
  echo "${DEFAULT_USER} ALL=(ALL) NOPASSWD: ALL" > "/etc/sudoers.d/010_${DEFAULT_USER}-nopasswd"
  chmod 0440 "/etc/sudoers.d/010_${DEFAULT_USER}-nopasswd"

  # Remove first-boot SSH warning banner and ensure host keys exist
  rm -f /etc/ssh/sshd_config.d/rename_user.conf /etc/ssh/sshd_config.d/*userconf*
  ssh-keygen -A

  # Install system packages
  apt-get update
  apt-get install -y --no-install-recommends \
    python3 python3-venv python3-pip \
    ffmpeg libusb-1.0-0 curl tar ca-certificates \
    network-manager dnsmasq-base dnsmasq hostapd iptables iw rfkill \
    i2c-tools python3-libgpiod gpiod \
    chromium cage

  # Python virtualenv & app dependencies
  INSTALL_DIR="/opt/fpvfeedshare"
  chmod +x "$INSTALL_DIR/pi/setup-hotspot.sh" "$INSTALL_DIR/pi/start-hdmi-kiosk.sh" "$INSTALL_DIR/pi/apply-update.sh"
  python3 -m venv "$INSTALL_DIR/.venv"
  "$INSTALL_DIR/.venv/bin/pip" install --no-cache-dir --upgrade pip
  "$INSTALL_DIR/.venv/bin/pip" install --no-cache-dir -r "$INSTALL_DIR/requirements.txt"

  # MediaMTX ARM64
  TMP_MTX="$(mktemp -d)"
  curl -fsSL "https://github.com/bluenviron/mediamtx/releases/download/${MEDIAMTX_VER}/mediamtx_${MEDIAMTX_VER}_linux_arm64v8.tar.gz" -o "$TMP_MTX/mediamtx.tar.gz"
  tar -xzf "$TMP_MTX/mediamtx.tar.gz" -C "$TMP_MTX" mediamtx
  install -m 0755 "$TMP_MTX/mediamtx" /usr/local/bin/mediamtx
  rm -rf "$TMP_MTX"

  # DJI / HaloOS USB udev rule
  cp "$INSTALL_DIR/pi/udev/99-dji-halo.rules" /etc/udev/rules.d/99-dji-halo.rules

  # Enable I2C & UART for Argon ONE M.2 power button, fan control, and clean power-cut
  echo "i2c-dev" > /etc/modules-load.d/fpvfeed-i2c.conf
  CFG_TXT="/boot/firmware/config.txt"
  [[ -f "$CFG_TXT" ]] || CFG_TXT="/boot/config.txt"
  if [[ -f "$CFG_TXT" ]]; then
    grep -q "^dtparam=i2c_arm=on" "$CFG_TXT" || echo "dtparam=i2c_arm=on" >> "$CFG_TXT"
    grep -q "^enable_uart=1" "$CFG_TXT" || echo "enable_uart=1" >> "$CFG_TXT"
  fi

  # Systemd services
  cp "$INSTALL_DIR/pi/systemd/fpvfeed-wifi.service" /etc/systemd/system/
  cp "$INSTALL_DIR/pi/systemd/fpvfeed-mediamtx.service" /etc/systemd/system/
  cp "$INSTALL_DIR/pi/systemd/fpvfeed-server.service" /etc/systemd/system/
  cp "$INSTALL_DIR/pi/systemd/fpvfeed-hdmi.service" /etc/systemd/system/
  cp "$INSTALL_DIR/pi/systemd/fpvfeed-argon.service" /etc/systemd/system/
  install -D -m 0755 "$INSTALL_DIR/pi/argon-poweroff.sh" /lib/systemd/system-shutdown/fpvfeed-argon-poweroff
  chmod +x "$INSTALL_DIR/pi/argon_daemon.py" "$INSTALL_DIR/pi/argon-poweroff.sh"

  sed -i "s/^User=.*/User=${DEFAULT_USER}/" /etc/systemd/system/fpvfeed-hdmi.service
  mkdir -p /var/lib/systemd/linger
  touch "/var/lib/systemd/linger/${DEFAULT_USER}"
  chown -R "${DEFAULT_USER}:${DEFAULT_USER}" "$INSTALL_DIR"

  # Disable stock hostapd/dnsmasq system services (FPVFeedShare manages them dynamically)
  systemctl stop hostapd dnsmasq 2>/dev/null || true
  systemctl disable hostapd dnsmasq 2>/dev/null || true
  systemctl mask hostapd 2>/dev/null || true

  # Ensure Wi-Fi is not soft-blocked and enable all services on boot
  systemctl disable systemd-rfkill.service systemd-rfkill.socket 2>/dev/null || true
  systemctl enable NetworkManager.service ssh.service \
    fpvfeed-wifi.service fpvfeed-mediamtx.service fpvfeed-server.service fpvfeed-hdmi.service fpvfeed-argon.service

  # Skip first-boot user wizard since pi user is already configured
  systemctl disable userconfig.service 2>/dev/null || true

  # Clean apt caches to keep image small
  apt-get clean
  rm -rf /var/lib/apt/lists/*
'

# Restore resolv.conf and remove copied qemu binary if we placed one
rm -f "$MOUNT_DIR/etc/resolv.conf"
if [[ -n "$RESOLV_BACKUP" ]]; then
  cp -a "$RESOLV_BACKUP" "$MOUNT_DIR/etc/resolv.conf"
fi
if [[ "$COPIED_QEMU" -eq 1 ]]; then
  rm -f "$MOUNT_DIR/usr/bin/qemu-aarch64-static"
elif [[ "$COPIED_QEMU" -eq 2 ]]; then
  rm -f "$MOUNT_DIR/usr/bin/qemu-aarch64"
fi

echo "==> Unmounting image before shrinking..."
for mp in "$MOUNT_DIR/dev/pts" "$MOUNT_DIR/dev" "$MOUNT_DIR/proc" "$MOUNT_DIR/sys" "$BOOT_MP"; do
  umount "$mp"
done
umount "$MOUNT_DIR"

echo "==> Shrinking root filesystem to keep image compact..."
e2fsck -f -y "$ROOT_PART" || true
BLOCK_COUNT="$(resize2fs -P "$ROOT_PART" 2>/dev/null | awk -F': ' '/Estimated minimum size/ {print $2}')"
BLOCK_SIZE="$(tune2fs -l "$ROOT_PART" | awk -F': +' '/^Block size:/ {print $2}')"
if [[ -n "$BLOCK_COUNT" && -n "$BLOCK_SIZE" ]]; then
  # Add ~512 MB headroom; Raspberry Pi OS expands to full SD/SSD on first boot.
  HEADROOM_BLOCKS=$(( (512 * 1024 * 1024) / BLOCK_SIZE ))
  TARGET_BLOCKS=$(( BLOCK_COUNT + HEADROOM_BLOCKS ))
  resize2fs "$ROOT_PART" "$TARGET_BLOCKS"

  PART_START_SECTORS="$(parted -ms "$LOOP_DEV" unit s print | awk -F: '$1==2 {gsub("s","",$2); print $2}')"
  PART_SIZE_BYTES=$(( TARGET_BLOCKS * BLOCK_SIZE ))
  PART_END_SECTORS=$(( PART_START_SECTORS + (PART_SIZE_BYTES + 511) / 512 + 2048 ))
  parted --script "$LOOP_DEV" ---pretend-input-tty unit s resizepart 2 "${PART_END_SECTORS}s" <<< "Yes" || true

  losetup -d "$LOOP_DEV"
  LOOP_DEV=""

  NEW_IMG_BYTES=$(( (PART_END_SECTORS + 4096) * 512 ))
  CUR_IMG_BYTES="$(stat -c%s "$IMG_PATH")"
  if (( NEW_IMG_BYTES < CUR_IMG_BYTES )); then
    truncate -s "$NEW_IMG_BYTES" "$IMG_PATH"
  fi
else
  losetup -d "$LOOP_DEV"
  LOOP_DEV=""
fi

echo "==> Compressing to $OUT_XZ..."
xz -T0 -6 -c "$IMG_PATH" > "$OUT_XZ"
(cd "$DIST_DIR" && sha256sum "$(basename "$OUT_XZ")" > "$(basename "$OUT_XZ").sha256")

echo ""
echo "=========================================================="
echo "Image build complete!"
echo "  File   : $OUT_XZ"
echo "  SHA256 : ${OUT_XZ}.sha256"
echo "  Size   : $(du -h "$OUT_XZ" | cut -f1)"
echo "Flash directly with Raspberry Pi Imager (Use custom) or balenaEtcher."
echo "=========================================================="
