# OS Disk Image Forensic Analysis (`2026-10-06-raspios-trixie-arm64-lite.img`)

This document summarizes the complete inspection and verification of the Hyperion 3D appliance disk image:
`2026-10-06-raspios-trixie-arm64-lite.img` (`6,748,635,136` bytes / ~6.29 GiB).

---

## 1. Partition Table Layout (DOS MBR)

| Partition | Type | Start Sector | Byte Offset | Size (Sectors) | Size | Mount / Role |
| :---: | :--- | :---: | :---: | :---: | :---: | :--- |
| **1** | `0x0C` (FAT32 LBA) | `16,384` | `8,388,608` | `1,048,576` | `512 MiB` | `/boot/firmware` (`PARTUUID=27b94958-01`) |
| **2** | `0x83` (Linux ext4) | `1,064,960` | `545,259,520` | `12,115,968` | `~5.78 GiB` | `/` (`PARTUUID=27b94958-02`) |

---

## 2. What Is Inside the Image

### A. `bootfs` Partition (`/boot/firmware/`)
Extracted into [`system/bootfs/`](../system/bootfs/):
* **`config.txt`**: Enables I²C Bus 1 (`dtparam=i2c_arm=on`) at **400 kHz** (`dtparam=i2c_arm_baudrate=400000`), VC4 KMS DRM (`dtoverlay=vc4-kms-v3d`), `arm_64bit=1`, and `arm_boost=1`.
* **`cmdline.txt`**: Boots `root=PARTUUID=27b94958-02`, masks `userconfig.service` (`systemd.mask=userconfig.service`) to prevent headless first-boot hangs, sets Wi-Fi regulatory domain (`cfg80211.ieee80211_regdom=IN`), and unblocks RF (`rfkill.default_state=1`).
* **`ssh` & `user-data`**: Pre-enables SSH and first-boot configuration.
* **`/boot/firmware/scanner_project/`**: An earlier fallback mirror of the application (`main.py` 73,636 B). The live runtime installation on `rootfs` is newer (`101,909` B).

### B. `rootfs` Application Installations (`/opt/hyperion` & `/opt/scanner_project`)
Comparing every file across both installations inside partition 2:
* `/opt/hyperion/` and `/opt/scanner_project/` are **byte-for-byte identical** across all Python source files, static assets, vendor Three.js libraries (`three.module.js`, `OrbitControls.js`), 3D examples (`box`, `cylinder`, `pawn`, `vase`), deploy scripts, and tests.
* Only `/opt/scanner_project/` additionally contained provisioning markers (`.provisioned`, `.hyperion_provisioned`), legacy `files/`/`files(1)/`/`files(2)/` backups, and `server/static/index.html.orig` (excluded from the clean Git repository).
* Note on case sensitivity: inside `rootfs`, `server/static/` contained both `index.html` (73,783 B, canonical current UI) and an older `INDEX.html` (64,851 B). On case-insensitive filesystems (Windows/macOS), extracting both overwrites one with the other; this repository preserves strictly the canonical **73,783-byte `server/static/index.html`**.

### C. `rootfs` System Services & Networking (`/etc/`)
Extracted into [`system/etc/`](../system/etc/):
* **Scanner Daemons**: `hyperion.service` (canonical) and `scanner.service` (compatibility alias) run `/opt/hyperion/venv/bin/python3 /opt/hyperion/main.py` under dedicated user/group `hyperion:hyperion` (`SupplementaryGroups=i2c gpio spi`), with `AmbientCapabilities=CAP_NET_BIND_SERVICE CAP_SYS_TIME CAP_SYS_BOOT`, `ProtectSystem=full`, and `OnFailure=hyperion-failure-dump@%n.service`.
* **Scan Retention Timer**: `scan-cleanup.timer` triggers `scan-cleanup.service` (`/opt/scanner_project/deploy/cleanup_scans.py` with `RETENTION_DAYS=10`).
* **USB Automount**: `99-usb-automount.rules` + `usb-mount@.service` auto-mount plugged USB drives (`ntfs-3g` fallback to default mount) under `/media/%I`.
* **Wi-Fi AP & Local DNS (`hostapd` + `dnsmasq` + `avahi-daemon`)**:
  * `hostapd.conf`: `ssid=Hyperion-3D`, `wpa_passphrase=hyperion123`, `country_code=IN`, `hw_mode=g`, `channel=6`, WPA2-PSK CCMP.
  * **Important Observed Discrepancy**: Inside the raw image snapshot, `system/etc/dnsmasq.conf`, `system/etc/systemd/system/hostapd.service.d/override.conf`, and `system/etc/NetworkManager/dnsmasq-shared.d/hyperion.conf` still reference **`10.0.0.1`**, whereas `config.py`, `config.yaml`, and `deploy/setup_hotspot.sh` standardize on **`10.42.0.1/24`**. Running `sudo bash /opt/hyperion/deploy/setup_hotspot.sh` on the Pi harmonizes `/etc/dnsmasq.conf` to `10.42.0.x` (note that `hostapd.service.d/override.conf` should also be updated from `10.0.0.1/24` to `10.42.0.1/24` if relying on `hostapd` override at boot).

---

## 3. Code Quality & Automated Test Audit

Executed against the extracted codebase on Windows with `MOCK_HARDWARE=1`:
* **Linter (`ruff check .`)**: **0 errors** (all checks passed).
* **Test Suite (`pytest`)**:
  * **188 passed** across kinematics, binary WebSocket streaming, OLED/WebUI sync, filtering, sensor correction, API control sync, autostop, cleanup, adaptive meshing, glossy surface filtering, height probe, pointcloud filtering, shutdown safety, and security tests.
  * **2 collection errors** in legacy `tests/test_solid_shape_classifier.py` and `tests/test_solid_shape_smoothing.py` (reference removed symbols `analyze_and_smooth_cloud` / `analyze_and_smooth_shape` from `shape_mesher.py` after the `shape_ai.py` refactor).
  * **6 test failures on Windows** (4 Windows-platform-specific: POSIX `chmod(0o500)` / read-only `os.replace` in `test_scans_dir.py` and `bash` execution in `test_sensor_correction.py::TestDeployToPiScript`; plus 2 UI/API drift assertions in `test_shape_ai.py` checking `mesh_data["shape"]` and `id="aiBox"`).
