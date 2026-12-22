#!/usr/bin/env bash
# Configure router-grade Wi-Fi hotspot on Raspberry Pi 4B using hostapd + dnsmasq.
# Works reliably with iPhone, Android, and DJI Goggles 2 (HaloOS) scan lists.
# NetworkManager is cleanly handed wlan0 back when switching to Client Wi-Fi mode.
set -euo pipefail

IFACE="${1:-wlan0}"
SSID="${FPV_SSID:-FPV-Live}"
PASS="${FPV_PASS:-fpv12345}"
IP_CIDR="${FPV_IP_CIDR:-10.42.0.1/24}"
BAND="${FPV_BAND:-2.4ghz}"
REGDOM="${WIFI_REGDOM:-US}"

HOSTAPD_CONF="/run/fpvfeed-hostapd.conf"
HOSTAPD_PID="/run/fpvfeed-hostapd.pid"
DNSMASQ_CONF="/run/fpvfeed-dnsmasq.conf"
DNSMASQ_PID="/run/fpvfeed-dnsmasq.pid"
LEASE_FILE="/var/lib/misc/dnsmasq.leases"

IP_ONLY="${IP_CIDR%%/*}"
SUBNET_PREFIX="${IP_ONLY%.*}"

stop_pidfile() {
  local pf="$1"
  if [[ -f "$pf" ]]; then
    local pid
    pid="$(cat "$pf" 2>/dev/null || true)"
    if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
      kill "$pid" 2>/dev/null || true
      sleep 0.3
      kill -9 "$pid" 2>/dev/null || true
    fi
    rm -f "$pf"
  fi
}

if ! command -v hostapd >/dev/null 2>&1 || ! command -v dnsmasq >/dev/null 2>&1; then
  echo "ERROR: hostapd and dnsmasq are required." >&2
  exit 1
fi

# Stop any previous FPVFeedShare AP daemons and legacy NM hotspot profiles
stop_pidfile "$HOSTAPD_PID"
stop_pidfile "$DNSMASQ_PID"
pkill -f "$HOSTAPD_CONF" 2>/dev/null || true
pkill -f "$DNSMASQ_CONF" 2>/dev/null || true
if command -v nmcli >/dev/null 2>&1; then
  nmcli connection down fpv-hotspot >/dev/null 2>&1 || true
  nmcli connection delete fpv-hotspot >/dev/null 2>&1 || true
  nmcli connection down fpv-client >/dev/null 2>&1 || true
fi

# Unblock Wi-Fi radio and wait for wlan0 to appear
command -v rfkill >/dev/null 2>&1 && rfkill unblock wifi || true
command -v iw >/dev/null 2>&1 && iw reg set "$REGDOM" || true

for _ in $(seq 1 15); do
  if [[ -d "/sys/class/net/$IFACE" ]]; then
    break
  fi
  sleep 1
done

if [[ ! -d "/sys/class/net/$IFACE" ]]; then
  echo "ERROR: Interface $IFACE not found." >&2
  exit 1
fi

# Hand wlan0 cleanly to hostapd (keep NetworkManager running for Ethernet/Client mode)
if command -v nmcli >/dev/null 2>&1; then
  nmcli dev set "$IFACE" managed no >/dev/null 2>&1 || true
  sleep 0.5
fi

# Assign static IP to the AP interface
ip addr flush dev "$IFACE" || true
ip link set "$IFACE" up || true
ip addr add "$IP_CIDR" dev "$IFACE"

write_hostapd_conf() {
  local hw_mode="$1"
  local channel="$2"
  cat > "$HOSTAPD_CONF" <<EOF
interface=$IFACE
driver=nl80211
ssid=$SSID
ignore_broadcast_ssid=0
country_code=$REGDOM
ieee80211d=1
ieee80211n=1
wmm_enabled=1
hw_mode=$hw_mode
channel=$channel
macaddr_acl=0
auth_algs=1
wpa=2
wpa_passphrase=$PASS
wpa_key_mgmt=WPA-PSK
wpa_pairwise=CCMP
rsn_pairwise=CCMP
EOF
}

start_hostapd() {
  local hw_mode="$1"
  local channel="$2"
  write_hostapd_conf "$hw_mode" "$channel"
  hostapd -B -P "$HOSTAPD_PID" "$HOSTAPD_CONF"
}

echo "Starting hostapd hotspot '$SSID' on $IFACE ($IP_CIDR, requested band: $BAND)..."
if [[ "$BAND" == "5ghz" ]]; then
  if start_hostapd "a" "36"; then
    echo "Hotspot '$SSID' is UP on 5 GHz (channel 36)."
  else
    echo "5 GHz AP unavailable in current regulatory domain; falling back to 2.4 GHz (channel 6)..."
    stop_pidfile "$HOSTAPD_PID"
    start_hostapd "g" "6"
    echo "Hotspot '$SSID' is UP on 2.4 GHz (channel 6)."
  fi
else
  start_hostapd "g" "6"
  echo "Hotspot '$SSID' is UP on 2.4 GHz (channel 6)."
fi

# Start dnsmasq for fast DHCP leases & instant RTSP goggles discovery
mkdir -p "$(dirname "$LEASE_FILE")"
cat > "$DNSMASQ_CONF" <<EOF
interface=$IFACE
bind-interfaces
domain-needed
bogus-priv
dhcp-range=${SUBNET_PREFIX}.10,${SUBNET_PREFIX}.200,255.255.255.0,12h
dhcp-option=3,${IP_ONLY}
dhcp-option=6,${IP_ONLY}
dhcp-leasefile=$LEASE_FILE
pid-file=$DNSMASQ_PID
no-resolv
EOF

dnsmasq --conf-file="$DNSMASQ_CONF"
echo "dnsmasq DHCP server started for ${SUBNET_PREFIX}.10-${SUBNET_PREFIX}.200."
echo "Hotspot '$SSID' is ready at http://${IP_ONLY}:8080/"
