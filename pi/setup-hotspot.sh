#!/usr/bin/env bash
# Configure persistent Wi-Fi hotspot on Raspberry Pi OS Bookworm (NetworkManager).
# Tries 5 GHz (channel 36) first, then falls back cleanly to 2.4 GHz (channel 6).
set -euo pipefail

CON_NAME="fpv-hotspot"
IFACE="${1:-wlan0}"
SSID="${FPV_SSID:-FPV-Live}"
PASS="${FPV_PASS:-fpv12345}"
IP_CIDR="${FPV_IP_CIDR:-10.42.0.1/24}"
BAND="${FPV_BAND:-2.4ghz}"
REGDOM="${WIFI_REGDOM:-US}"

if ! command -v nmcli >/dev/null 2>&1; then
  echo "ERROR: nmcli (NetworkManager) is required." >&2
  exit 1
fi

# Unblock Wi-Fi radio and ensure NetworkManager manages the interface
command -v rfkill >/dev/null 2>&1 && rfkill unblock wifi || true
command -v iw >/dev/null 2>&1 && iw reg set "$REGDOM" || true
nmcli radio wifi on || true
nmcli dev set "$IFACE" managed yes || true

# Wait up to 20s for wlan0 firmware/driver to become ready after boot
for _ in $(seq 1 20); do
  STATE="$(nmcli -t -f DEVICE,STATE dev 2>/dev/null | awk -F: -v d="$IFACE" '$1==d {print $2}')"
  if [[ -n "$STATE" && "$STATE" != "unmanaged" && "$STATE" != "unavailable" ]]; then
    echo "Interface $IFACE is ready (state: $STATE)."
    break
  fi
  sleep 1
done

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
    wifi-sec.proto rsn \
    wifi-sec.pairwise ccmp \
    wifi-sec.group ccmp \
    wifi-sec.psk "$PASS" \
    ipv4.method shared \
    ipv4.addresses "$IP_CIDR" \
    ipv6.method ignore
  nmcli connection modify "$CON_NAME" 802-11-wireless.powersave 2 2>/dev/null || true
  nmcli connection modify "$CON_NAME" wifi-sec.pmf disable 2>/dev/null || true
  nmcli connection up "$CON_NAME"
}

echo "Configuring hotspot '$SSID' on $IFACE ($IP_CIDR, requested band: $BAND)..."
if [[ "$BAND" == "5ghz" ]]; then
  if create_ap "a" "36"; then
    echo "Hotspot '$SSID' is UP on 5 GHz (channel 36)."
  else
    echo "5 GHz AP unavailable in current regulatory domain; falling back to 2.4 GHz (channel 6)..."
    nmcli connection delete "$CON_NAME" >/dev/null 2>&1 || true
    create_ap "bg" "6"
    echo "Hotspot '$SSID' is UP on 2.4 GHz (channel 6)."
  fi
else
  create_ap "bg" "6"
  echo "Hotspot '$SSID' is UP on 2.4 GHz (channel 6)."
fi

nmcli connection modify "$CON_NAME" connection.autoconnect-priority 100
echo "Done. Hotspot will auto-start on every boot."
