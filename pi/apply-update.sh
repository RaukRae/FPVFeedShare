#!/usr/bin/env bash
# Safely updates /opt/fpvfeedshare in place from a .tar.gz or .zip archive.
# Preserves /opt/fpvfeedshare/data (config.json, admin password, logo, custom frame).
set -euo pipefail

ARCHIVE="${1:-}"
INSTALL_DIR="/opt/fpvfeedshare"

if [[ -z "$ARCHIVE" || ! -f "$ARCHIVE" ]]; then
  echo "Usage: sudo bash pi/apply-update.sh <update.tar.gz|update.zip>" >&2
  exit 1
fi

exec > >(tee /tmp/fpvfeed-last-update.log) 2>&1

TMP_DIR="$(mktemp -d -t fpvfeed-update-XXXXXX)"
cleanup() {
  rm -rf "$TMP_DIR"
  case "$ARCHIVE" in
    /tmp/fpvfeed-upload.*) rm -f "$ARCHIVE" ;;
  esac
}
trap cleanup EXIT

echo "==> Extracting update archive..."
case "$ARCHIVE" in
  *.tar.gz|*.tgz)
    tar -xzf "$ARCHIVE" -C "$TMP_DIR"
    ;;
  *.zip)
    if command -v unzip >/dev/null 2>&1; then
      unzip -q "$ARCHIVE" -d "$TMP_DIR"
    else
      python3 -c "import zipfile, sys; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])" "$ARCHIVE" "$TMP_DIR"
    fi
    ;;
  *)
    echo "ERROR: Unsupported archive format: $ARCHIVE" >&2
    exit 1
    ;;
esac

# Handle both flat archives and GitHub single-folder archives (e.g. FPVFeedShare-main/)
SRC_ROOT="$TMP_DIR"
if [[ ! -f "$SRC_ROOT/src/server.py" ]]; then
  CANDIDATE="$(find "$TMP_DIR" -mindepth 1 -maxdepth 2 -type f -path '*/src/server.py' | head -n 1 || true)"
  if [[ -n "$CANDIDATE" ]]; then
    SRC_ROOT="$(dirname "$(dirname "$CANDIDATE")")"
  fi
fi

if [[ ! -f "$SRC_ROOT/src/server.py" ]]; then
  echo "ERROR: Update archive does not contain src/server.py" >&2
  exit 1
fi

echo "==> Updating code in $INSTALL_DIR (keeping data/ intact)..."
mkdir -p "$INSTALL_DIR"
for item in src web pi requirements.txt config.default.json README.md; do
  if [[ -e "$SRC_ROOT/$item" ]]; then
    rm -rf "$INSTALL_DIR/$item"
    cp -a "$SRC_ROOT/$item" "$INSTALL_DIR/$item"
  fi
done

chmod +x "$INSTALL_DIR"/pi/*.sh "$INSTALL_DIR/pi/argon_daemon.py" 2>/dev/null || true

# Choose a non-root user for the HDMI kiosk (prefer 'pi', never 'root')
RUN_USER="pi"
if ! id "$RUN_USER" >/dev/null 2>&1; then
  RUN_USER="$(awk -F: '$3>=1000 && $3<60000 {print $1; exit}' /etc/passwd || true)"
  [[ -n "$RUN_USER" ]] || RUN_USER="pi"
fi
OWNER="${RUN_USER}:${RUN_USER}"
if id "$RUN_USER" >/dev/null 2>&1; then
  chown -R "$OWNER" "$INSTALL_DIR/src" "$INSTALL_DIR/web" "$INSTALL_DIR/pi" "$INSTALL_DIR/requirements.txt" "$INSTALL_DIR/config.default.json" "$INSTALL_DIR/README.md" 2>/dev/null || true
fi

# Refresh systemd units and Argon shutdown hook if present
for unit in fpvfeed-wifi.service fpvfeed-mediamtx.service fpvfeed-server.service fpvfeed-hdmi.service fpvfeed-argon.service; do
  if [[ -f "$INSTALL_DIR/pi/systemd/$unit" ]]; then
    cp "$INSTALL_DIR/pi/systemd/$unit" "/etc/systemd/system/$unit"
  fi
done
if id "$RUN_USER" >/dev/null 2>&1; then
  sed -i "s/^User=.*/User=${RUN_USER}/" /etc/systemd/system/fpvfeed-hdmi.service 2>/dev/null || true
fi
if [[ -f "$INSTALL_DIR/pi/argon-poweroff.sh" ]]; then
  install -D -m 0755 "$INSTALL_DIR/pi/argon-poweroff.sh" /lib/systemd/system-shutdown/fpvfeed-argon-poweroff
fi

systemctl daemon-reload

# Best-effort pip update (non-fatal when offline at the field)
if [[ -x "$INSTALL_DIR/.venv/bin/pip" && -f "$INSTALL_DIR/requirements.txt" ]]; then
  "$INSTALL_DIR/.venv/bin/pip" install -q --no-cache-dir -r "$INSTALL_DIR/requirements.txt" || true
fi

echo "==> Restarting FPVFeedShare services..."
systemctl restart fpvfeed-mediamtx.service fpvfeed-argon.service 2>/dev/null || true
systemctl restart fpvfeed-server.service
systemctl restart fpvfeed-hdmi.service 2>/dev/null || true

echo "==> Update complete! Settings, password, logo, and frame were preserved."
