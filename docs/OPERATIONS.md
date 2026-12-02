# Hyperion 3D — System Operations & Deployment Guide

This guide covers system administration, systemd service management, Wi-Fi hotspot operations, diagnostic procedures, and update workflows for the Hyperion 3D OS appliance.

---

## 1. Systemd Service Lifecycle & Security Model

Hyperion 3D runs as a hardened, unprivileged systemd daemon (`hyperion.service`) running under dedicated user and group `hyperion:hyperion`.

### Service Control Commands
```bash
# Check service status
sudo systemctl status hyperion.service

# Restart the scanner daemon
sudo systemctl restart hyperion.service

# Stop the scanner daemon
sudo systemctl stop hyperion.service

# Inspect live journal logs
sudo journalctl -u hyperion.service -f -o cat
```

### Security & Privilege Sandboxing
The systemd service unit enforces Linux capabilities and filesystem boundaries:
* `AmbientCapabilities=CAP_NET_BIND_SERVICE CAP_SYS_TIME`: Allows binding to standard HTTP port 80 and adjusting kernel clock time without full root permissions.
* `ProtectSystem=full`: System directories (`/usr`, `/boot`, `/etc`) are mounted read-only for the daemon process.
* `ReadWritePaths=/var/lib/hyperion /var/log/hyperion /opt/hyperion/scans`: Limits write access strictly to designated state, logging, and scan directories.

### Automated Failure Recovery
If `hyperion.service` encounters an unhandled fatal error, systemd automatically triggers `hyperion-failure-dump@%n.service`:
* Captures the last 200 lines from `journalctl` directly to `/var/log/hyperion/crash.log`.
* Inspect crash logs:
```bash
cat /var/log/hyperion/crash.log
```

---

## 2. Wi-Fi Access Point & Network Configuration

The appliance broadcasts a standalone Access Point without requiring an external router or upstream internet connection:
* **SSID:** `Hyperion-3D`
* **WPA2 Password:** `hyperion123`
* **Static Gateway IP:** `10.42.0.1` (Subnet: `10.42.0.1/24`)
* **mDNS Web URL:** `http://hyperion3d.local` or `http://10.42.0.1`

### Captive-Portal & Mobile Operating System Assistance
Modern smartphones (iOS and Android) check for upstream internet connectivity when joining Wi-Fi networks:
1. **iOS "No Internet Connection" Banner:** Tap the `Hyperion-3D` Wi-Fi connection, select "Keep Wi-Fi Connection" or "Use Without Internet". Disable "Private Wi-Fi Address" for seamless mDNS resolution.
2. **Android Cellular Data Fallback:** Android may automatically route web traffic over mobile cellular data if the Wi-Fi network lacks upstream WAN routing. When prompted, tap "Stay Connected to Wi-Fi", or temporarily disable cellular mobile data while operating the scanner.

---

## 3. CLI Diagnostics & Hardware Testing Recipes

> [!CAUTION]
> **Hardware Bus Contention Rule:** Always stop the background systemd service before executing manual GPIO, I2C, or stepper test scripts. If two processes access the BCM GPIO or I2C registers simultaneously, hardware lockups or motor jitter will occur:
> ```bash
> sudo systemctl stop hyperion.service
> ```

### Diagnostic Commands

#### 1. Inspect Port 80 Web Binding
To inspect port 80 without false-positive matches against auxiliary ports (such as `:8000` or `:8080`), use strict spacing:
```bash
ss -tulpn | grep ':80 '
```

#### 2. Verify I2C Bus Devices (ToF Sensor & OLED)
```bash
# VL53L0X is at 0x29, SSD1306 OLED is at 0x3C
i2cdetect -y 1
```

#### 3. Test Turntable and Z-Axis Stepper Motors Manually
```bash
sudo systemctl stop hyperion.service
python3 /opt/hyperion/deploy/test_stepper_raw.py
sudo systemctl start hyperion.service
```

#### 4. Test Bicolor Front-Panel Status LED
```bash
sudo systemctl stop hyperion.service
python3 /opt/hyperion/deploy/test_led.py --cycle
sudo systemctl start hyperion.service
```

---

## 4. Automated Scan Retention Policy (`scan-cleanup.timer`)

A systemd timer triggers `deploy/cleanup_scans.py` daily:
* **FIFO Count Quota:** Retains the newest $N=30$ scans; excess older scans are automatically pruned.
* **Disk Space Safety:** If free storage drops below 15%, oldest scans are pruned until free space is restored.
* **Clock-Sync Gate:** Scans are never purged by age if the system clock has not been verified, preventing RTC-less false positive deletions.
