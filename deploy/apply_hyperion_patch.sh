#!/usr/bin/env bash
# ==============================================================================
# Hyperion 3D Master Appliance Patch Script
# Applies:
#   1. System Hostname & mDNS (http://hyperion3d.local)
#   2. Always-On Hotspot "Hyperion-3D" (10.42.0.1)
#   3. Standard Web Port 80 Capabilities (CAP_NET_BIND_SERVICE)
#   4. Restarts hyperion/scanner services
# ==============================================================================

set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "[-] Error: This script must be run as root (use sudo)."
    exit 1
fi

echo "=================================================================="
echo "Applying Hyperion 3D Appliance Updates..."
echo "=================================================================="

# 1. Hostname & Hosts
echo "[1/4] Setting hostname to hyperion3d..."
hostnamectl set-hostname hyperion3d 2>/dev/null || echo "hyperion3d" > /etc/hostname
sed -i 's/127.0.1.1.*/127.0.1.1\thyperion3d/' /etc/hosts || echo -e "127.0.1.1\thyperion3d" >> /etc/hosts

# 2. Configure Hotspot & mDNS
echo "[2/4] Executing Hotspot & Network setup..."
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
bash "${SCRIPT_DIR}/setup_hotspot.sh"

# 3. Grant Port 80 permissions
echo "[3/4] Ensuring Python virtualenv can bind to Port 80..."
PY_BIN="/opt/hyperion/venv/bin/python"
if [ -f "${PY_BIN}" ]; then
    REAL_PY=$(readlink -f "${PY_BIN}")
    setcap 'cap_net_bind_service=+ep' "${REAL_PY}" 2>/dev/null || true
fi

# 4. Reload and restart systemd service
echo "[4/4] Restarting scanner service..."
if systemctl is-active --quiet scanner.service 2>/dev/null; then
    systemctl restart scanner.service
    echo "[*] scanner.service restarted."
fi

echo "=================================================================="
echo "[*] Hyperion 3D Appliance patch applied successfully!"
echo "    Hotspot SSID: Hyperion-3D (Password: hyperion123)"
echo "    Access URL:   http://hyperion3d.local or http://10.42.0.1"
echo "=================================================================="
