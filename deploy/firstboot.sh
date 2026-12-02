#!/usr/bin/env bash
# ==============================================================================
# Zero-Touch First-Boot Provisioning Script for Raspberry Pi OS Lite (Bookworm)
# Target Hardware: Raspberry Pi 4 (64-bit)
# Usage: Copy `scanner_project` onto the SD card `bootfs` partition
#        (/boot/firmware/scanner_project) and trigger via cmdline.txt or systemd.
# ==============================================================================

set -euo pipefail

LOG_FILE="/var/log/scanner_firstboot.log"
exec > >(tee -a "${LOG_FILE}") 2>&1

echo "=================================================================="
echo "[$(date -Is)] Starting DIY 3D Scanner First-Boot Provisioning..."
echo "=================================================================="

# Determine Bookworm boot partition path (/boot/firmware on Bookworm, /boot fallback)
if [ -d "/boot/firmware" ]; then
    BOOT_DIR="/boot/firmware"
else
    BOOT_DIR="/boot"
fi

SRC_DIR="${BOOT_DIR}/scanner_project"
DEST_DIR="/opt/hyperion"
CONFIG_TXT="${BOOT_DIR}/config.txt"

# 1. Enable Hardware I2C Bus 1 (GPIO 2 SDA / GPIO 3 SCL)
echo "[1/6] Configuring I2C in ${CONFIG_TXT} and /etc/modules..."
if ! grep -q "^dtparam=i2c_arm=on" "${CONFIG_TXT}"; then
    echo "" >> "${CONFIG_TXT}"
    echo "# Enable I2C Bus 1 for VL53L0X (0x29) and SSD1306 OLED (0x3C)" >> "${CONFIG_TXT}"
    echo "dtparam=i2c_arm=on" >> "${CONFIG_TXT}"
    echo "dtparam=i2c_arm_baudrate=400000" >> "${CONFIG_TXT}"
fi

if ! grep -q "^i2c-dev" /etc/modules; then
    echo "i2c-dev" >> /etc/modules
fi
modprobe i2c-dev || true
modprobe i2c-bcm2835 || true

# 2. Wait for network connectivity and install system packages
echo "[2/6] Waiting for network and installing APT dependencies..."
for i in {1..30}; do
    if ping -c 1 -W 2 deb.debian.org >/dev/null 2>&1; then
        break
    fi
    sleep 2
done

export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y --no-install-recommends \
    python3 \
    python3-venv \
    python3-pip \
    python3-dev \
    build-essential \
    swig \
    i2c-tools \
    libgpiod-dev \
    python3-lgpio \
    libjpeg-dev \
    zlib1g-dev \
    libfreetype6-dev \
    libopenblas-dev \
    libgomp1

# 3. Copy project files from SD card bootfs to /opt/hyperion
echo "[3/6] Deploying application files to ${DEST_DIR}..."
mkdir -p "${DEST_DIR}"
if [ -d "${SRC_DIR}" ]; then
    cp -r "${SRC_DIR}/." "${DEST_DIR}/"
else
    echo "ERROR: Source directory ${SRC_DIR} not found!"
    exit 1
fi

# Ensure hyperion system user and group exist before setting ownership
if ! id -u hyperion >/dev/null 2>&1; then
    echo "[*] Creating hyperion system user..."
    useradd -r -s /usr/sbin/nologin -U -d /var/lib/hyperion -G dialout,gpio,i2c hyperion 2>/dev/null || \
    useradd -r -s /bin/false -d /var/lib/hyperion hyperion 2>/dev/null || true
fi

# Allow hyperion user to invoke systemctl poweroff / reboot without password
echo "hyperion ALL=(ALL) NOPASSWD: /bin/systemctl poweroff, /bin/systemctl reboot, /sbin/poweroff, /sbin/shutdown" > /etc/sudoers.d/020_hyperion-poweroff
chmod 0440 /etc/sudoers.d/020_hyperion-poweroff

mkdir -p "${DEST_DIR}/scans" /var/lib/hyperion /var/log/hyperion
chown -R hyperion:hyperion "${DEST_DIR}/scans" /var/lib/hyperion /var/log/hyperion
if [ -f "${DEST_DIR}/calibration.json" ] && [ ! -f /var/lib/hyperion/calibration.json ]; then
    cp -p "${DEST_DIR}/calibration.json" /var/lib/hyperion/calibration.json
    chown hyperion:hyperion /var/lib/hyperion/calibration.json
fi
chmod +x "${DEST_DIR}/deploy/firstboot.sh"

# 4. Build Python Virtual Environment & Install Dependencies
echo "[4/6] Creating Python virtual environment and installing requirements..."
if [ -d "/opt/scanner_project/venv" ] && [ ! -f "${DEST_DIR}/venv/bin/python3" ]; then
    echo "[*] Seeding venv from offline pre-baked template..."
    cp -a /opt/scanner_project/venv "${DEST_DIR}/venv"
    chown -R hyperion:hyperion "${DEST_DIR}/venv"
elif [ ! -f "${DEST_DIR}/venv/bin/python3" ]; then
    python3 -m venv --system-site-packages "${DEST_DIR}/venv"
fi

if ping -c 1 -W 2 deb.debian.org >/dev/null 2>&1; then
    "${DEST_DIR}/venv/bin/pip" install --upgrade pip setuptools wheel || true
    "${DEST_DIR}/venv/bin/pip" install --no-cache-dir -r "${DEST_DIR}/requirements.txt" || true
fi

# 5. Install and enable the systemd service & configure Hyperion Hotspot
echo "[5/6] Installing service and setting up Hyperion-3D Hotspot..."
chmod +x "${DEST_DIR}/deploy/setup_hotspot.sh"
bash "${DEST_DIR}/deploy/setup_hotspot.sh" || true

cp "${DEST_DIR}/deploy/hyperion.service" /etc/systemd/system/hyperion.service
systemctl daemon-reload
systemctl disable scanner.service 2>/dev/null || true
systemctl enable hyperion.service
systemctl restart hyperion.service

# 6. Mark provisioning complete so firstboot only runs once
echo "[6/6] Marking provisioning complete..."
touch "${DEST_DIR}/.provisioned"
mv "${SRC_DIR}" "${BOOT_DIR}/scanner_project_installed" || true

echo "=================================================================="
echo "[$(date -Is)] Provisioning finished! Hyperion 3D live at http://hyperion3d.local (10.42.0.1)"
echo "=================================================================="
