# Hyperion 3D — Hardware, Kinematics & Optical Specification

This document details the mechanical kinematics, stepper driver electrical specifications, wiring pinouts, and optical sensor physics for the Hyperion 3D Cylindrical Laser Scanner.

---

## 1. Kinematics & Geometric Center Calibration

The Hyperion 3D scanner employs a cylindrical polar-coordinate scanning architecture with two motorized axes:
* **$\theta$-Axis (Turntable Platter):** Rotates the object through $360^\circ$ increments directly above the spindle center $(x=0, y=0)$.
* **$Z$-Axis (Linear Rail Lift):** Translates the optical distance sensor vertically along precision lead screws.

```
                  +---------------------------+
                  |  Linear Rail Carriage     |
                  |  VL53L0X Optical Sensor   |
                  +-------------+-------------+
                                |
                                |  d (measured ToF distance)
                                v
               [ Object Surface: r = Center - d ]
                                |
   <------------------ Center Distance ------------------>
  =========================================================
  [Turntable Center (0, 0)]                    [Sensor Lens]
```

### Coordinate Transformation
For each angular step $\theta$ (in radians) and vertical height $Z$ (in mm):
1. Raw sensor distance $d$ is corrected via the distance calibration table:
   $$d_{\text{cal}} = \text{correct\_distance}(d)$$
2. Vertical rail tilt is compensated using the linear slope $z_{\text{tilt}}$:
   $$d_{\text{eff}} = d_{\text{cal}} - (Z \times z_{\text{tilt}})$$
3. Cartesian coordinates are projected using the calibrated centerline constant:
   $$r = \max(2.0, \text{Center\_Distance} - d_{\text{eff}})$$
   $$x = r \cdot \cos(\theta), \quad y = r \cdot \sin(\theta), \quad z = Z$$

### True Center Distance Constant
* **Standard Hardware Center:** `168.0 mm` (horizontal distance from the optical sensor lens window to the turntable rotation center).
* **Calibration Range:** Adjustable between `60.0 mm` and `200.0 mm` in `config.yaml` or dynamically via `/api/calibration`.

---

## 2. Stepper Drivers & Electrical Power Handling

The motion controller accommodates standard plug-in stepper driver carrier modules (**Pololu A4988** or **TI DRV8825**).

### Microstepping Jumper Configuration Conflict

| Driver Type | Microstepping | Hardware Jumper Settings | Steps / Rev | Steps / mm ($Z$, 2.0 mm Pitch) | Steps / Deg ($\theta$, 1:1) |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **A4988** | **1/16** | `MS1=HIGH, MS2=HIGH, MS3=HIGH` | **3,200** | **1,600** | **8.889** |
| **DRV8825** | **1/32** | `MODE0=HIGH, MODE1=HIGH, MODE2=HIGH` | **6,400** | **3,200** | **17.778** |
| **DRV8825** | **1/16** | `MODE0=LOW, MODE1=LOW, MODE2=HIGH` | **3,200** | **1,600** | **8.889** |

> [!WARNING]
> Jumper Conflict: Tying all three microstep mode jumpers to 3.3V produces **1/16** microstepping on an A4988, but **1/32** microstepping on a DRV8825. If swapping to a DRV8825 without altering hardware jumpers, configure `microsteps: 32` in `config.yaml` to ensure motor scaling remains accurate.

### Reference Voltage ($V_{\text{ref}}$) Formulas
Set the driver trimmer potentiometer with a ceramic screwdriver while measuring between the wiper and GND:
* **A4988** (with $R_{\text{sense}} = 0.100\,\Omega$ or $0.050\,\Omega$):
  $$I_{\text{max}} = \frac{V_{\text{ref}}}{8 \times R_{\text{sense}}} \implies V_{\text{ref}} = I_{\text{target}} \times 8 \times R_{\text{sense}}$$
  *For a $1.0\text{ A}$ target on $R_{100}$ ($0.100\,\Omega$): $V_{\text{ref}} = 0.80\text{ V}$.*
* **DRV8825** (internal $R_{\text{sense}} = 0.100\,\Omega$):
  $$I_{\text{max}} = 2 \times V_{\text{ref}} \implies V_{\text{ref}} = \frac{I_{\text{target}}}{2}$$
  *For a $1.0\text{ A}$ target: $V_{\text{ref}} = 0.50\text{ V}$.*

### Power Decoupling & Logic Level Protection
* **VMOT Decoupling:** Connect a **$100\,\mu\text{F}$ low-ESR electrolytic capacitor** directly across `VMOT` and `GND` adjacent to each driver module. Operating without decoupling capacitors will permanently damage driver FETs from motor back-EMF voltage spikes.
* **Logic Levels (VCC/VDD):** Must be powered strictly from Raspberry Pi **3.3V** rail. Do not connect 5V to driver logic pins to prevent back-powering Raspberry Pi BCM GPIOs above their 3.3V absolute maximum rating.

---

## 3. VL53L0X Optical Cone Physics & Measurement Limits

The **STMicroelectronics VL53L0X** is a 940 nm VCSEL (Vertical-Cavity Surface-Emitting Laser) Time-of-Flight sensor. Understanding its optical physics is essential for accurate point-cloud analysis:

```
        Lens Window
            [#]
           / | \
          /  |  \   25° Full Field-of-View (FoV) Cone
         /   |   \
        /    |    \
       /     |     \
      /      |      \
     [=======+=======]
      Footprint W = 2 * d * tan(12.5°)
```

### Optical Cone Footprint Size
The optical emission and return cone has an aperture angle of **$25^\circ$ (full angle)**:
$$\text{Footprint Diameter } W = 2 \cdot d \cdot \tan\left(\frac{25^\circ}{2}\right) \approx 2 \cdot d \cdot \tan(12.5^\circ) \approx 0.443 \cdot d$$

At standard operating distances:
* At $d = 115\text{ mm}$ (object radius $53\text{ mm}$): Footprint diameter $W \approx \mathbf{51\text{ mm}}$.
* At $d = 140\text{ mm}$ (object radius $28\text{ mm}$): Footprint diameter $W \approx \mathbf{62\text{ mm}}$.
* At $d = 168\text{ mm}$ (turntable center axis): Footprint diameter $W \approx \mathbf{74\text{ mm}}$.
* At $d = 190\text{ mm}$ (far edge of turntable): Footprint diameter $W \approx \mathbf{84\text{ mm}}$.

### Resolution Limits & Physical Implications
1. **Spatial Averaging:** Return photons collected by the SPAD (Single Photon Avalanche Diode) array are integrated across the entire illuminated spot. Sharp edges, small crevices ($< 5\text{ mm}$), or fine surface textures are smoothed out by optical integration.
2. **Top-Edge Cone Spillover:** When the laser carriage reaches the top rim of a box or cylinder, the lower half of the cone illuminates the object while the upper half sees empty background air ($d \approx 168\text{--}190\text{ mm}$). This photon mixture causes raw distances to artificially increase near the rim. The `shape_mesher` pipeline includes an edge spillover filter to counteract this geometric distortion.
3. **Specular and Dark Surfaces:** Glossy, dark matte, or transparent materials alter photon return counts. Optimal scan results require light-colored, non-glossy, diffuse surfaces.
