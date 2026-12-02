# Hyperion 3D — Complete Hardware Wiring Diagram & Schematic Guide

This guide documents the complete electrical wiring, GPIO pin assignments, power distribution, stepper driver configuration, I²C bus topology, and custom carrier / HMI PCB interconnects for the **Hyperion 3D Cylindrical Laser Scanner** (verified against `config.py`, `hardware/`, and the physical PCB build).

---

## 1. System Electrical Block Diagram

```mermaid
flowchart LR
    PSU["12V DC Barrel Jack (3A-5A)"] -->|12V VMOT + 100uF Caps| STEP_THETA["Driver 1: Turntable A4988/DRV8825"]
    PSU -->|12V VMOT + 100uF Caps| STEP_Z["Driver 2: Z-Axis A4988/DRV8825"]
    PSU -->|12V IN| BUCK["HW-064 5.1V Buck Converter"]
    BUCK -->|5.1V Regulated + C_OUT1| RPI["Raspberry Pi 4 / 5 (40-Pin Header)"]

    RPI -->|3.3V Logic VDD + GND| STEP_THETA
    RPI -->|3.3V Logic VDD + GND| STEP_Z
    RPI -->|"GPIO 17 (STEP) / GPIO 27 (DIR)"| STEP_THETA
    RPI -->|"GPIO 22 (STEP) / GPIO 23 (DIR)"| STEP_Z

    STEP_THETA -->|4-Wire Coil A/B| MOT_THETA["NEMA 17 Turntable Motor (Theta)"]
    STEP_Z -->|4-Wire Coil A/B| MOT_Z["NEMA 17 Linear Lift Motor (Z)"]

    RPI -->|"I2C1: GPIO 2 (SDA) / GPIO 3 (SCL) @ 400kHz"| TOF["VL53L0X ToF Laser Sensor (0x29)"]
    RPI -->|"10-Pin HMI Ribbon Harness"| HMI["Hyperion 3D HMI Front Panel"]
    HMI --- OLED["0.96in SSD1306 OLED (I2C 0x3C)"]
    HMI --- BTN["3x Tactile Buttons: GPIO 5 / 6 / 13 -> GND"]
    HMI --- LED["Bicolor Status LED: GPIO 24 (Red) / GPIO 25 (Green)"]
```

---

## 2. Master Wiring Schematic (ASCII)

```text
                       12V DC Barrel Jack (3A - 5A)
                       ┌───────────┴───────────┐
                       │ +12V                  │ GND (Common Ground Star)
                       ▼                       ▼
        ┌──────────────────────────────┐     ┌─────────────────────────────┐
        │   HW-064 Buck Step-Down      │     │ 100uF Low-ESR Decoupling    │
        │   12V IN  ──►  5.1V OUT      │     │ across VMOT & GND per       │
        └──────────────┬───────────────┘     │ stepper driver (C1, C2)     │
                       │ 5.1V (Pins 2,4)     └─────────────────────────────┘
                       ▼
┌─────────────────────────────────────────────────────────────────────────┐
│                    RASPBERRY PI 4 / 5 (40-PIN GPIO)                     │
│                                                                         │
│  Pin 1  (3.3V) ──┬──► Driver VDD, MS1/MS2/MS3, VL53L0X VIN, OLED VDD    │
│  Pin 2  (5V)   ◄─┴──  5.1V Buck OUT+ (shared with Pin 4)                │
│  Pin 6  (GND)  ◄────  Common GND (Buck OUT-, Drivers, HMI, VL53L0X)     │
│                                                                         │
│  I2C Bus 1 (400 kHz, internal 1.8k pull-ups on Pi):                     │
│    Pin 3  (GPIO 2 / SDA) ──┬──► VL53L0X SDA (0x29)                      │
│                            └──► HMI Pin -> SSD1306 OLED SDA (0x3C)      │
│    Pin 5  (GPIO 3 / SCL) ──┬──► VL53L0X SCL (0x29)                      │
│                            └──► HMI Pin -> SSD1306 OLED SCK (0x3C)      │
│                                                                         │
│  Turntable Motor (Theta - Driver 1: A4988 / DRV8825):                   │
│    Pin 11 (GPIO 17) ──────────► STEP                                    │
│    Pin 13 (GPIO 27) ──────────► DIR                                     │
│    (Optional EN)    ──────────► ENABLE (Active-LOW, or tied to GND)     │
│                                                                         │
│  Z-Axis Lift Motor (Z - Driver 2: A4988 / DRV8825):                     │
│    Pin 15 (GPIO 22) ──────────► STEP                                    │
│    Pin 16 (GPIO 23) ──────────► DIR                                     │
│    (Optional EN)    ──────────► ENABLE (Active-LOW, or tied to GND)     │
│                                                                         │
│  HMI Front Panel (10-Pin Ribbon Harness):                                │
│    Pin 29 (GPIO 5)  ──────────► SW1 MENU (Active-LOW to GND)            │
│    Pin 31 (GPIO 6)  ──────────► SW2 START / PAUSE (Active-LOW to GND)   │
│    Pin 33 (GPIO 13) ──────────► SW3 STOP / HOME Z (Active-LOW to GND)   │
│    Pin 18 (GPIO 24) ──[220Ω]──► D1 Red Anode (Scanning / Busy)          │
│    Pin 22 (GPIO 25) ──[220Ω]──► D1 Green Anode (Idle / Complete)        │
└─────────────────────────────────────────────────────────────────────────┘
```

> [!CAUTION]
> **3.3V Logic Rail Rule:** Power A4988/DRV8825 `VDD`, `VL53L0X`, and `SSD1306` strictly from **3.3V (Pin 1 / Pin 17)**. Never feed 5V into driver `VDD` or I²C pull-ups, as Raspberry Pi BCM GPIOs are not 5V-tolerant.

> [!WARNING]
> **Motor Driver Decoupling & Hot-Plug Safety:** Always fit a **100 µF (≥25V) low-ESR electrolytic capacitor** across `VMOT` and `GND` right next to each stepper driver (`C1`, `C2`). Never disconnect or reconnect NEMA 17 motor coils while 12V `VMOT` power is applied.

---

## 3. Complete GPIO & Physical Pinout Table

| Subsystem | Function | BCM GPIO | Physical Pin | Direction / Pull | Address / Notes |
| :--- | :--- | :---: | :---: | :--- | :--- |
| **Power** | 5.1V Regulated Input | — | Pin 2, Pin 4 | Power In | Fed from HW-064 5.1V buck converter |
| **Power** | 3.3V Logic Supply | — | Pin 1, Pin 17 | Power Out | Supplies driver VDD, OLED, VL53L0X |
| **Ground** | Common Reference | — | Pin 6, 9, 14, 20, 25, 30, 34, 39 | Ground | Star-tied with 12V PSU & buck GND |
| **I²C Bus 1** | `SDA` (Serial Data) | **GPIO 2** | **Pin 3** | Bidirectional | Shared: VL53L0X (`0x29`) & OLED (`0x3C`) |
| **I²C Bus 1** | `SCL` (Serial Clock) | **GPIO 3** | **Pin 5** | Output | 400 kHz fast mode (`dtparam=i2c_arm_baudrate=400000`) |
| **Turntable (θ)** | `STEP` Pulse | **GPIO 17** | **Pin 11** | Output | Cosine-ramped microstep pulses (`3200/rev` @ 1/16) |
| **Turntable (θ)** | `DIR` Direction | **GPIO 27** | **Pin 13** | Output | `HIGH` = CW (`THETA_DIR_CW = True`) |
| **Z-Axis Lift** | `STEP` Pulse | **GPIO 22** | **Pin 15** | Output | `1600 steps/mm` on 2.0 mm pitch T8 lead screw |
| **Z-Axis Lift** | `DIR` Direction | **GPIO 23** | **Pin 16** | Output | `HIGH` = UP (`Z_DIR_UP = True`) |
| **HMI Buttons** | `SW1` MENU | **GPIO 5** | **Pin 29** | Input (Pull-Up) | Momentary switch to GND (50 ms debounce) |
| **HMI Buttons** | `SW2` START / PAUSE | **GPIO 6** | **Pin 31** | Input (Pull-Up) | Momentary switch to GND (50 ms debounce) |
| **HMI Buttons** | `SW3` STOP / HOME Z | **GPIO 13** | **Pin 33** | Input (Pull-Up) | Momentary switch to GND; hold `SW1+SW3` 2s for Test Mode |
| **Status LED** | Red Channel (`D1`) | **GPIO 24** | **Pin 18** | Output / PWM | Active-HIGH (`LED_ACTIVE_HIGH = True`), use 220 Ω series resistor |
| **Status LED** | Green Channel (`D1`) | **GPIO 25** | **Pin 22** | Output / PWM | Active-HIGH (`LED_ACTIVE_HIGH = True`), use 220 Ω series resistor |

*(Optional `ENABLE` pins `PIN_ENABLE`, `PIN_ENABLE_THETA`, `PIN_ENABLE_Z` default to `None` in `config.py` and can be assigned via `config.yaml` or environment variables if wired to GPIO instead of tied LOW to GND.)*

---

## 4. Stepper Driver Connections (A4988 vs. DRV8825)

### Standard A4988 Pin Connections (1/16 Microstepping)

```text
        A4988 Carrier Module
     ┌────────────────────────┐
GND ─┤ ENABLE            VMOT ├─ +12V (with 100uF cap to GND)
3.3V─┤ MS1                GND ├─ 12V Power GND
3.3V─┤ MS2                 2B ├─ Motor Coil B-
3.3V─┤ MS3                 2A ├─ Motor Coil B+
3.3V─┤ RESET               1A ├─ Motor Coil A+
3.3V─┤ SLEEP (tie w/ RST)  1B ├─ Motor Coil A-
GPIO ├─ STEP              VDD ├─ 3.3V (Pi Pin 1)
GPIO ├─ DIR               GND ├─ Logic GND (Pi Pin 6)
     └────────────────────────┘
```

### Microstepping Jumper Table

| Driver | Target Microstepping | `MS1 / MODE0` | `MS2 / MODE1` | `MS3 / MODE2` | `config.yaml` Setting |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **A4988** | **1/16** *(Default)* | `HIGH (3.3V)` | `HIGH (3.3V)` | `HIGH (3.3V)` | `stepper_driver_type: "A4988"`, `microsteps: 16` |
| **DRV8825** | **1/32** | `HIGH (3.3V)` | `HIGH (3.3V)` | `HIGH (3.3V)` | `stepper_driver_type: "DRV8825"`, `microsteps: 32` |
| **DRV8825** | **1/16** | `LOW (GND)` | `LOW (GND)` | `HIGH (3.3V)` | `stepper_driver_type: "DRV8825"`, `microsteps: 16` |

*(For current-limit $V_{\text{ref}}$ calculations and decoupling details, see [HARDWARE.md](HARDWARE.md).)*

---

## 5. Custom Carrier & HMI Panel Reference Renders & Hardware Photos

### Main Power & Motion Carrier PCB (`MOD1` Buck + `U1` Z-Axis + `U2` Turntable + 40-Pin Pi Header)
![Main Power & Motion Carrier PCB Layout](images/pcb_carrier_layout.jpg)

### HMI Front Panel PCB (`0.96" OLED` + `SW1–SW3` + `D1` Status LED + 10-Pin Ribbon Harness)
![HMI Front Panel 3D Render](images/pcb_hmi_panel_3d.jpg)
![HMI Front Panel PCB Layout](images/pcb_hmi_panel_layout.jpg)

### Physical Assembled Hardware
| Full Scanner Assembly | Z-Axis Tower & Turntable Wiring |
| :---: | :---: |
| <img src="images/hardware_scanner_overview.jpg" alt="Full Scanner Assembly" width="360"> | <img src="images/hardware_z_axis_turntable.jpg" alt="Z-Axis Tower & Turntable Wiring" width="360"> |

| Carrier Board Top View | Carrier Board Wired Harness |
| :---: | :---: |
| <img src="images/hardware_carrier_board_top.jpg" alt="Assembled Carrier Board Top View" width="360"> | <img src="images/hardware_carrier_wired.jpg" alt="Assembled Carrier Board Wired" width="360"> |

| HMI Panel (`TEST MODE`) | HMI Panel (`NET` Info) |
| :---: | :---: |
| <img src="images/hardware_hmi_oled_test_mode.jpg" alt="Assembled HMI OLED Panel Test Mode" width="360"> | <img src="images/hardware_hmi_oled_net.jpg" alt="Assembled HMI OLED Panel Network Screen" width="360"> |
