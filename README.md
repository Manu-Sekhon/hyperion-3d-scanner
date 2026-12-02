# Hyperion 3D Cylindrical Laser Scanner

**Hyperion 3D** is a turnkey embedded 3D laser scanner operating system, hardware controller, and offline 3D web studio engineered for **Raspberry Pi 4 / 5** (Debian 13 Trixie / Bookworm 64-bit). It runs as an autonomous, router-free Wi-Fi appliance (`Hyperion-3D` AP) with real-time WebSocket point-cloud streaming, physical SSD1306 OLED + button panel control, shape-adaptive watertight STL meshing, and automated calibration/retention tooling.

---

## System Architecture

```mermaid
graph TD
    Client["Phone / Tablet / Laptop Browser"] <-->|"HTTP Port 80 & Binary WebSocket"| FastAPI["FastAPI + WebSocket Server (server/app.py)"]
    FastAPI <--> Controller["ScannerController (main.py)"]
    Controller <--> Motors["Dual A4988 / DRV8825 Steppers (hardware/motors.py)"]
    Controller <--> ToF["VL53L0X ToF Laser Sensor (hardware/sensor.py)"]
    Controller <--> UI["SSD1306 OLED + 3 Buttons + Status LED (hardware/ui_panel.py)"]
    Controller <--> Pipeline["Point Cloud & Shape-Adaptive STL Mesher (pipeline/)"]
    Pipeline --> Exports[("Watertight .STL / .PLY / .XYZ")]
```

---

## Real-World Scan Showcase

| Physical Object | Reconstructed Watertight 3D STL Mesh |
| :---: | :---: |
| <img src="docs/images/scan_apple_real.jpg" alt="Physical yellow apple" width="320"> | <img src="docs/images/scan_apple_3d_mesh.jpg" alt="Reconstructed 3D STL mesh of apple" width="320"> |

---

## Hardware Build & OLED Interface Gallery

| Full Scanner Assembly | Z-Axis Tower, VL53L0X & Turntable |
| :---: | :---: |
| <img src="docs/images/hardware_scanner_overview.jpg" alt="Assembled Hyperion 3D Scanner" width="360"> | <img src="docs/images/hardware_z_axis_turntable.jpg" alt="Z-axis lead screw, VL53L0X sensor, and turntable" width="360"> |

| `FAST` Preset (`64pt · 2.0mm`) | `STANDARD` Preset (`160pt · 1.0mm`) | `HIGH_RES` Preset (`320pt · 0.5mm`) |
| :---: | :---: | :---: |
| <img src="docs/images/hardware_hmi_oled_fast.jpg" alt="OLED FAST preset" width="240"> | <img src="docs/images/hardware_hmi_oled_standard.jpg" alt="OLED STANDARD preset" width="240"> | <img src="docs/images/hardware_hmi_oled_highres.jpg" alt="OLED HIGH_RES preset" width="240"> |

| `NET` (AP & IP Info) | `TEST MODE` (7 Diagnostics) | `POWER OFF` (Park Z & Halt) |
| :---: | :---: | :---: |
| <img src="docs/images/hardware_hmi_oled_net.jpg" alt="OLED network info screen" width="240"> | <img src="docs/images/hardware_hmi_oled_test_mode.jpg" alt="OLED test mode screen" width="240"> | <img src="docs/images/hardware_hmi_oled_power_off.jpg" alt="OLED power off screen" width="240"> |

---

## Hardware & Wiring Diagram

| Component | Specification | Interface / BCM GPIO |
| :--- | :--- | :--- |
| **Compute** | Raspberry Pi 4 (2GB+) or Raspberry Pi 5 | 40-pin GPIO + Wi-Fi AP (`wlan0`) |
| **Laser ToF Sensor** | STMicroelectronics VL53L0X (940 nm) | I²C Bus 1 (`GPIO 2` SDA / `GPIO 3` SCL, `0x29`, 400 kHz) |
| **Front-Panel OLED** | 0.96" SSD1306 (128×64 Monochrome) | I²C Bus 1 (`GPIO 2` SDA / `GPIO 3` SCL, `0x3C`) |
| **Turntable Stepper (θ)** | NEMA 17 + A4988 / DRV8825 | `GPIO 17` (`STEP`), `GPIO 27` (`DIR`) |
| **Z-Axis Lift Stepper (Z)** | NEMA 17 + T8 2.0 mm Lead Screw | `GPIO 22` (`STEP`), `GPIO 23` (`DIR`) |
| **Control Buttons** | 3× Momentary Push Buttons (Active-LOW) | `GPIO 5` (MENU), `GPIO 6` (START/PAUSE), `GPIO 13` (STOP/HOME) |
| **Status LED** | Bicolor Red/Green LED | `GPIO 24` (Red), `GPIO 25` (Green) |
| **Power** | 12V 3A–5A DC (`VMOT`) + HW-064 5.1V Buck (`Pi`) | 100 µF decoupling caps per driver, shared GND |

For full electrical schematics, 40-pin header mapping, microstepping jumper tables, and KiCad PCB/hardware build photos, see **[docs/WIRING_DIAGRAM.md](docs/WIRING_DIAGRAM.md)** and **[docs/HARDWARE.md](docs/HARDWARE.md)**.

---

## Repository Structure

```text
.
├── main.py                      # Core scanner state machine & hardware orchestration
├── config.py / config.yaml      # Centralized GPIO pinout, kinematics, presets & network config
├── calibration.json             # Default sensor & turntable center calibration
├── autostop.py                  # Empty-turntable & top-of-object auto-stop rules
├── meshing.py / shape_mesher.py # Cylindrical reconstruction & watertight binary STL mesher
├── shape_ai.py                  # Footprint classification & adaptive smoothing memory
├── hardware/                    # Motor, VL53L0X ToF sensor, I2C lock & SSD1306 OLED drivers
├── pipeline/                    # Point-cloud projection, mesh & shape-adaptive STL pipeline
├── server/                      # FastAPI REST/WebSocket backend & offline Three.js web UI
│   └── static/examples/         # Built-in 3D test models (box, cylinder, pawn, vase)
├── deploy/                      # Systemd units, firstboot/hotspot scripts, udev rules & hardware tests
├── system/                      # Extracted OS image configs (bootfs/ and etc/ systemd, hostapd, dnsmasq)
├── scripts/                     # Image sync (sync_to_image.py) & WebSocket benchmark tools
├── tools/                       # Distance sensor calibration CLI (sensor_cal.py)
├── tests/                       # Automated pytest suite
└── docs/                        # Wiring diagram, OS image analysis, API, hardware & operations guides
```

---

## Quick Start

### 1. Using the Turnkey OS Appliance
1. Flash `2026-10-06-raspios-trixie-arm64-lite.img` to a 16 GB+ MicroSD card (Raspberry Pi Imager or `dd`).
2. Power on the scanner — the OLED shows the **HYPERION 3D** boot splash for 3 seconds.
3. Connect to Wi-Fi SSID **`Hyperion-3D`** (password: **`hyperion123`**).
4. Open **`http://hyperion3d.local`** or **`http://10.42.0.1`** in any browser.

### 2. Local Development & Testing (Mock Hardware)
```bash
python -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt pytest ruff httpx pyyaml
MOCK_HARDWARE=1 pytest -q --ignore=tests/test_solid_shape_classifier.py --ignore=tests/test_solid_shape_smoothing.py
ruff check .
```

---

## Documentation Index

* **[Wiring Diagram & PCB Reference](docs/WIRING_DIAGRAM.md)** — Full electrical schematics, pinouts, power/decoupling & build photos
* **[OS Image Forensic Analysis](docs/OS_IMAGE_ANALYSIS.md)** — Partition layout, extracted `/etc` & `/boot/firmware` audit, test results
* **[Full Appliance OS Guide](docs/APPLIANCE_OS_GUIDE.md)** — Detailed 1,100-line appliance setup, OLED flows & calibration notes
* **[Hardware & Optical Physics](docs/HARDWARE.md)** — Kinematics, A4988/DRV8825 $V_{\text{ref}}$, VL53L0X 25° optical cone physics
* **[REST & WebSocket API](docs/API.md)** — Complete endpoint & binary WebSocket protocol reference
* **[Operations & Deployment](docs/OPERATIONS.md)** — `systemd` hardening, hotspot troubleshooting & CLI diagnostics
* **[Security Policy](SECURITY.md)** & **[Changelog](CHANGELOG.md)**

---

## License

MIT License
