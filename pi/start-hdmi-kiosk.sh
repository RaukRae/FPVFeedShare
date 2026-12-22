#!/usr/bin/env bash
# Launches Chromium in fullscreen kiosk mode showing http://127.0.0.1:8080/hdmi
# Works on both Raspberry Pi OS Lite (via cage Wayland kiosk) and Desktop (X11/Wayland).
set -euo pipefail

URL="http://127.0.0.1:8080/hdmi"
CHROME="$(command -v chromium-browser || command -v chromium || true)"

if [[ -z "$CHROME" ]]; then
  echo "ERROR: Chromium is not installed." >&2
  exit 1
fi

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export WLR_LIBINPUT_NO_DEVICES=1

# Wait briefly for the local server to become ready
for _ in $(seq 1 20); do
  if curl -sf "http://127.0.0.1:8080/api/status" >/dev/null 2>&1; then
    break
  fi
  sleep 0.5
done

FLAGS=(
  --kiosk
  --noerrdialogs
  --no-first-run
  --password-store=basic
  --disable-infobars
  --disable-session-crashed-bubble
  --disable-features=Translate,MediaRouter
  --enable-features=AcceleratedVideoDecodeLinuxGL,AcceleratedVideoDecodeLinuxZeroCopyGL
  --ignore-gpu-blocklist
  --enable-gpu-rasterization
  --enable-zero-copy
  --disk-cache-size=1
  --media-cache-size=1
  --autoplay-policy=no-user-gesture-required
  --check-for-update-interval=31536000
  --app="$URL"
)

if [[ -n "${WAYLAND_DISPLAY:-}" ]]; then
  exec "$CHROME" --ozone-platform=wayland "${FLAGS[@]}"
elif command -v cage >/dev/null 2>&1 && [[ -z "${DISPLAY:-}" ]]; then
  exec cage -s -- "$CHROME" --ozone-platform=wayland "${FLAGS[@]}"
else
  exec "$CHROME" "${FLAGS[@]}"
fi
