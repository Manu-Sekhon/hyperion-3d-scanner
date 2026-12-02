# Changelog — Hyperion 3D Scanner OS

All notable changes, bug fixes, kinematic calibrations, and architectural remediations are documented in reverse-chronological order.

---

## [2.0.0] - 2026-11-06: Complete Architectural, Security & Codebase Remediation

### Architecture & Security Hardening
* **Non-Root Systemd Service:** Transitioned `hyperion.service` from root execution to a dedicated unprivileged system user (`hyperion:hyperion`). Granted Linux capabilities `CAP_NET_BIND_SERVICE` and `CAP_SYS_TIME` for port 80 web binding and system clock setting.
* **Failure Recovery Daemon:** Created `hyperion-failure-dump@.service` hooked via `OnFailure=` to automatically dump the last 200 systemd journal lines to `/var/log/hyperion/crash.log`.
* **Path Traversal Mitigation:** Hardened `DELETE /api/scans/{name}` and file downloads using `os.path.basename` and `Path.resolve()`. Directory traversal sequences (`..`, `/`, `\`) are strictly blocked with HTTP 400.
* **POSIX Clock Setting:** Replaced arbitrary shell invocation in `POST /api/time` with libc `clock_settime(CLOCK_REALTIME, ...)` and `timedatectl` arrays. Enforced sane bounds ($\ge 2026\text{-}01\text{-}01$).
* **Mutating API Authentication:** Added token and PIN authentication middleware (`X-API-Token`, `X-Hyperion-PIN`) protecting all mutating routes (`/api/time`, `/api/stop`, `DELETE /api/scans/*`, `/api/start`).
* **Hotspot Subnet Hardening:** Changed default AP subnet from `10.0.0.1/24` to `10.42.0.1/24` (*supersedes 10.0.0.1 to eliminate gateway collisions with upstream consumer routers*).

### Stepper Kinematics & Driver Abstraction
* **Driver Decoupling (A4988 vs DRV8825):** Created centralized `config.yaml` and `config.py` supporting explicit driver selection (`stepper_driver_type: "A4988" | "DRV8825"`) and dynamic kinematic calculations for `steps_per_mm_z` and `steps_per_deg_theta`.
* **Hardware Jumper Clarification:** Documented and resolved the microstepping jumper conflict (*A4988 all-HIGH = 1/16 microstepping; DRV8825 all-HIGH = 1/32 microstepping; DRV8825 1/16 requires MODE2=H only*).
* **Center Calibration Harmonization:** Standardized on hardware center constant `168.0 mm` across configuration, backend controller, and web UI.

### Mesher & Pipeline Improvements
* **Decimation Decoupling:** Replaced hardcoded 72-bin angular decimation in `shape_mesher.py` with dynamic density auto-detection (`n_theta` adapting to 64, 160, or 320 bins based on scan preset).
* **Baseline Height Preservation:** Lowered minimum valid fill threshold (`min_fill=4`) and preserved base flare geometry on circular, vase, and pawn models without vertical clipping.

### RTC-Less Scan Retention Daemon
* **Retention Policy Overhaul:** Rewrote `deploy/cleanup_scans.py` (*supersedes raw file mtime deletion*):
  1. *FIFO Count Quota:* Enforces strict upper bound of $N=30$ stored scans.
  2. *Disk Space Threshold:* Triggers cleanup only when free partition capacity falls below 15%.
  3. *Clock-Sync Gate:* Bypasses timestamp-based expiration unless clock synchronization is verified via NTP, timesyncd, or browser sync.

---

## [1.5.0] - 2026-11-05: Sensor Calibration Wizard & Interactive Modes

* **Sensor Calibration Wizard:** Introduced card distance calibration wizard (`/api/sensor/read`) with distance correction table persistence (`dist_table`) in `/opt/hyperion/calibration.json`.
* **Piecewise Linear Interpolation:** Integrated distance table interpolation and linear sensor correction in `hardware/sensor.py` (`read_mm`) to calibrate raw ToF laser readings in real time.
* **Display Mode Selector:** Added four-state `#modes` control bar (Points, Solid, Both, Replay) above view switches.

---

## [1.4.0] - 2026-11-02: Shape-Adaptive Meshing & Diagnostics Hub

* **Shape-Adaptive Watertight STL Mesher (`shape_mesher.py`):** Replaced legacy Open3D/NumPy dependency with lightweight pure-Python bilateral surface filtering.
* **Footprint Classification:** Integrated early-layer circular vs rectangular shape probe in web UI and controller.
* **Atomic Calibration Storage:** Added `calibration_api.py` with atomic write-and-rename JSON updates.
* **Diagnostics API (`log_api.py`):** Added `/api/log` exposing thermal stats, undervoltage throttled flags, disk usage, and journal tail.

---

## [1.3.0] - 2026-11-01: Optical Artifact Elimination & Clock Synchronization

* **Upper-Wall Cone Spillover Filter:** Identified and mitigated optical averaging where the sensor's 25° field-of-view overlaps background space near top edges, causing inward dome collapse (*superseded in 2.0.0 by shape-aware taper filtering*).
* **Offline Browser Clock Borrowing:** Added `POST /api/time` to synchronize Raspberry Pi system time from connecting browser clients without an RTC module.

---

## [1.2.0] - 2026-10-31: Zero-Points Anomaly & Workshop UI

* **WebGL Frustum Culling Fix:** Resolved issue where `BufferGeometry` initialized with 0 points had zero bounding sphere radius, causing Three.js to drop incoming points. Set `ptsMesh.frustumCulled = false`.
* **Canvas 2D Fallback:** Integrated fallback software 2D canvas orbit engine for environments where WebGL or hardware acceleration is unavailable.
* **Workshop Dark Theme:** Restyled Web UI with dark palette, 3D MDF build plate, and coordinate axes.

---

## [1.1.0] - 2026-10-30: Smooth Motion & USB Storage Automation

* **Cosine Ease-In/Ease-Out Stepping:** Implemented micro-ramped step interval calculations in `rotate_theta_smooth()` to eliminate turntable jerk.
* **Auto-Stop Scanning:** Engineered 5-layer consecutive empty-reading cutoff to prevent scanning empty air.
* **USB Automounting:** Added `99-usb-automount.rules` and `usb-mount@.service` (*superseded in 2.0.0 by non-root systemd BindsTo integration*).

---

## [1.0.0] - 2026-10-25: Appliance Foundation

* **Turnkey Appliance OS:** 64-bit Raspberry Pi OS Lite appliance with always-on Wi-Fi AP (`Hyperion-3D`) and zero-port access (`http://hyperion3d.local`).
* **Hardware Integration:** Dual A4988 stepper drivers, SSD1306 OLED interface, VL53L0X ToF laser distance sensor on I2C Bus 1 at 400 kHz fast mode.
