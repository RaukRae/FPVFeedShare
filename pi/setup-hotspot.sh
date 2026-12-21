#!/usr/bin/env bash
# Configure persistent Wi-Fi hotspot on Raspberry Pi OS Bookworm (NetworkManager).
# Tries 5 GHz (channel 36) first, then falls back cleanly to 2.4 GHz (channel 6).
set -euo pipefail

CON_NAME="fpv-hotspot"
IFACE="${1:-wlan0}"
SSID="${FPV_SSID:-FPV-Live}"
PASS="${FPV_PASS:-fpv12345}"
IP_CIDR="${FPV_IP_CIDR:-10.42.0.1/24}"

if ! command -v nmcli >/dev/null 2>&1; then
  echo "ERROR: nmcli (NetworkManager) is required." >&2
  exit 1
fi

nmcli connection delete "$CON_NAME" >/dev/null 2>&1 || true

# Try 5 GHz AP first (best throughput for 10+ viewers / HQ friends mode)
create_ap() {
  local band="$1"
  local channel="$2"
  nmcli connection add type wifi ifname "$IFACE" con-name "$CON_NAME" \
    autoconnect yes ssid "$SSID" \
    802-11-wireless.mode ap \
    802-11-wireless.band "$band" \
    802-11-wireless.channel "$channel" \
    wifi-sec.key-mgmt wpa-psk \
    wifi-sec.psk "$PASS" \
    ipv4.method shared \
    ipv4.addresses "$IP_CIDR" \
    ipv6.method ignore
  nmcli connection up "$CON_NAME"
}

echo "Configuring hotspot '$SSID' on $IFACE ($IP_CIDR)..."
if create_ap "a" "36"; then
  echo "Hotspot '$SSID' is UP on 5 GHz (channel 36)."
else
  echo "5 GHz AP unavailable in current regulatory domain; falling back to 2.4 GHz (channel 6)..."
  nmcli connection delete "$CON_NAME" >/dev/null 2>&1 || true
  create_ap "bg" "6"
  echo "Hotspot '$SSID' is UP on 2.4 GHz (channel 6)."
fi

nmcli connection modify "$CON_NAME" connection.autoconnect-priority 100
echo "Done. Hotspot will auto-start on every boot."
