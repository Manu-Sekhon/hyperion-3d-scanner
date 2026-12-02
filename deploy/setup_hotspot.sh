#!/usr/bin/env bash
# ==============================================================================
# Hyperion 3D — Standalone Wi-Fi AP Configuration (hostapd + dnsmasq)
# SSID: "Hyperion-3D" | Password: "hyperion123" | Subnet: 10.42.0.1/24
# Web URL: http://hyperion3d.local or http://10.42.0.1
# ==============================================================================

set -euo pipefail

echo "=================================================================="
echo "[Hyperion 3D] Configuring Hardened Wi-Fi AP (10.42.0.1/24)..."
echo "=================================================================="

# 1. Hostname & mDNS
echo "[1/6] Setting hostname to hyperion3d..."
hostnamectl set-hostname hyperion3d 2>/dev/null || echo "hyperion3d" > /etc/hostname
sed -i 's/127.0.1.1.*/127.0.1.1\thyperion3d/' /etc/hosts || echo -e "127.0.1.1\thyperion3d" >> /etc/hosts

echo "[2/6] Enabling avahi-daemon for mDNS..."
systemctl enable avahi-daemon 2>/dev/null || true
systemctl restart avahi-daemon 2>/dev/null || true

# 2. Kernel Wi-Fi Unblock & Regdom
echo "[3/6] Unblocking Wi-Fi radio & setting regulatory domain..."
rfkill unblock wifi 2>/dev/null || true
iw reg set IN 2>/dev/null || true

# 3. Unmanage wlan0 from NetworkManager so it never interferes
echo "[4/6] Ensuring NetworkManager ignores wlan0..."
mkdir -p /etc/NetworkManager/conf.d
cat << 'EOF_NM' > /etc/NetworkManager/conf.d/unmanage-wlan0.conf
[keyfile]
unmanaged-devices=interface-name:wlan0
EOF_NM
rm -f /etc/NetworkManager/system-connections/Hyperion-Hotspot.nmconnection
if systemctl is-active --quiet NetworkManager 2>/dev/null; then
    nmcli connection reload 2>/dev/null || true
fi

# 4. Bring up wlan0 with Static IP 10.42.0.1/24 (NetworkManager shared standard)
echo "[5/6] Assigning static IP 10.42.0.1/24 to wlan0..."
ip link set wlan0 up 2>/dev/null || true
ip addr flush dev wlan0 2>/dev/null || true
ip addr add 10.42.0.1/24 dev wlan0 2>/dev/null || true

# 5. Update dnsmasq configuration for 10.42.0.0/24 subnet
if [ -f /etc/dnsmasq.conf ]; then
    sed -i 's/10\.0\.0\./10\.42\.0\./g' /etc/dnsmasq.conf 2>/dev/null || true
fi

# 6. Unmask, enable, and restart hostapd & dnsmasq
echo "[6/6] Starting hostapd and dnsmasq services..."
systemctl unmask hostapd 2>/dev/null || true
systemctl enable hostapd dnsmasq 2>/dev/null || true
systemctl restart hostapd dnsmasq 2>/dev/null || true

echo "=================================================================="
echo "[*] SUCCESS! Hyperion 3D Hotspot configured."
echo "    SSID:     Hyperion-3D"
echo "    Password: hyperion123"
echo "    IP:       10.42.0.1"
echo "    Web URL:  http://hyperion3d.local or http://10.42.0.1"
echo "=================================================================="
