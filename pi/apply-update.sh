#!/usr/bin/env bash
# Safely updates /opt/fpvfeedshare in place from a .tar.gz or .zip archive.
# Preserves /opt/fpvfeedshare/data (config.json, admin password, logo, custom frame).
set -euo pipefail

ARCHIVE="${1:-}"
UPDATE_ID="${2:-}"
# Tests set this to a scratch folder; it is empty on the Pi.
ROOT="${FPVFEED_UPDATE_ROOT:-}"
INSTALL_DIR="$ROOT/opt/fpvfeedshare"
STATUS_FILE="$INSTALL_DIR/data/update-status.json"
LOG_FILE="$ROOT/tmp/fpvfeed-last-update.log"

if [[ -z "$ARCHIVE" || ! -f "$ARCHIVE" ]]; then
  echo "Usage: sudo bash pi/apply-update.sh <update.tar.gz|update.zip>" >&2
  exit 1
fi

exec > >(tee "$LOG_FILE") 2>&1

# The admin page shows this result. Messages must not contain quotes or backslashes.
write_status() {
  mkdir -p "$INSTALL_DIR/data"
  printf '{"id": "%s", "state": "%s", "message": "%s", "time": %s}\n' \
    "$UPDATE_ID" "$1" "$2" "$(date +%s)" > "$STATUS_FILE.tmp"
  mv -f "$STATUS_FILE.tmp" "$STATUS_FILE"
}

STEP="preparing the update"
ERROR_MESSAGE=""
fail() {
  ERROR_MESSAGE="$1"
  echo "ERROR: $1" >&2
  exit 1
}

TMP_DIR="$(mktemp -d -t fpvfeed-update-XXXXXX)"
cleanup() {
  local code=$?
  if (( code != 0 )); then
    write_status failed "${ERROR_MESSAGE:-The update stopped while $STEP.}" || true
  fi
  rm -rf "$TMP_DIR"
  case "$ARCHIVE" in
    /tmp/fpvfeed-upload.*) rm -f "$ARCHIVE" ;;
  esac
}
trap cleanup EXIT

write_status running "Installing the update"

STEP="unpacking the archive"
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
    fail "The update must be a .zip or .tar.gz archive."
    ;;
esac

# Handle both flat archives and GitHub single-folder archives (e.g. FPVFeedShare-main/)
SRC_ROOT="$TMP_DIR"
if [[ ! -f "$SRC_ROOT/src/server.py" ]]; then
  CANDIDATE="$(find "$TMP_DIR" -mindepth 3 -maxdepth 3 -type f -path '*/src/server.py' | head -n 1 || true)"
  if [[ -n "$CANDIDATE" ]]; then
    SRC_ROOT="$(dirname "$(dirname "$CANDIDATE")")"
  fi
fi

if [[ ! -f "$SRC_ROOT/src/server.py" ]]; then
  fail "The archive does not contain src/server.py."
fi

STEP="copying the new files"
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

STEP="updating the system services"
# Refresh systemd units and Argon shutdown hook if present
for unit in fpvfeed-wifi.service fpvfeed-mediamtx.service fpvfeed-server.service fpvfeed-hdmi.service fpvfeed-argon.service; do
  if [[ -f "$INSTALL_DIR/pi/systemd/$unit" ]]; then
    cp "$INSTALL_DIR/pi/systemd/$unit" "$ROOT/etc/systemd/system/$unit"
  fi
done
if id "$RUN_USER" >/dev/null 2>&1; then
  sed -i "s/^User=.*/User=${RUN_USER}/" "$ROOT/etc/systemd/system/fpvfeed-hdmi.service" 2>/dev/null || true
fi
if [[ -f "$INSTALL_DIR/pi/argon-poweroff.sh" ]]; then
  install -D -m 0755 "$INSTALL_DIR/pi/argon-poweroff.sh" "$ROOT/lib/systemd/system-shutdown/fpvfeed-argon-poweroff"
fi

systemctl daemon-reload

# Best-effort pip update (non-fatal when offline at the field)
if [[ -x "$INSTALL_DIR/.venv/bin/pip" && -f "$INSTALL_DIR/requirements.txt" ]]; then
  "$INSTALL_DIR/.venv/bin/pip" install -q --no-cache-dir -r "$INSTALL_DIR/requirements.txt" || true
fi

STEP="restarting the services"
echo "==> Restarting FPVFeedShare services..."
systemctl restart fpvfeed-mediamtx.service fpvfeed-argon.service 2>/dev/null || true
systemctl restart fpvfeed-server.service
systemctl restart fpvfeed-hdmi.service 2>/dev/null || true

STEP="waiting for the new version to start"
echo "==> Waiting for the new version to answer..."
STARTED=0
for _ in {1..45}; do
  if curl -fs --max-time 2 -o /dev/null http://127.0.0.1:8080/api/status; then
    STARTED=1
    break
  fi
  sleep 1
done
(( STARTED )) || fail "The new files were installed, but the server did not start."

VERSION="$(sed -n 's/^APP_VERSION = "\([0-9A-Za-z.-]*\)".*/\1/p' "$INSTALL_DIR/src/__init__.py" 2>/dev/null || true)"
write_status succeeded "Version ${VERSION:-unknown} is installed and running."

echo "==> Update complete! Settings, password, logo, and frame were preserved."
