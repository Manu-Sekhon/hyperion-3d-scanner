# Hyperion 3D — REST & WebSocket API Reference

The Hyperion 3D appliance backend exposes a high-performance REST and WebSocket interface for machine control, live telemetry, and scan management.

---

## 1. General Architecture & Authentication

* **Base URL:** `http://10.42.0.1` or `http://hyperion3d.local` (Port 80)
* **Authentication Scheme:**
  * When `HYPERION_API_TOKEN` or `HYPERION_PIN` is configured in `config.yaml` or system environment, mutating routes enforce authentication.
  * Supported headers:
    * `X-API-Token: <token>`
    * `X-Hyperion-PIN: <pin>`
    * Or query parameters: `?token=<token>`, `?pin=<pin>`
  * Unauthenticated mutating requests receive `401 Unauthorized`.

---

## 2. REST Endpoints

### Machine Telemetry & Control

#### `GET /api/status`
Returns real-time hardware status and scan progress.
* **Response (200 OK):**
```json
{
  "state": "IDLE",
  "preset": "STANDARD",
  "z_mm": 0.0,
  "theta_deg": 0.0,
  "progress_pct": 0.0,
  "layer": 0,
  "total_layers": 95,
  "point_count": 0,
  "last_dist_mm": 168.0,
  "message": ""
}
```

#### `POST /api/start`
Initiates a new scan session.
* **Headers:** `Content-Type: application/json`
* **Request Body:**
```json
{
  "preset": "STANDARD",
  "max_z_mm": 80.0,
  "samples": 5
}
```
* **Response (200 OK):** `{"status": "ok", "state": "SCANNING"}`
* **Error (409 Conflict):** If machine is already scanning or homing.

#### `POST /api/pause`
Toggles pause/resume state on the active scan.
* **Response (200 OK):** `{"status": "ok", "state": "PAUSED"}`

#### `POST /api/stop`
Aborts the current scan and safely parks the $Z$-axis carriage to home.
* **Response (200 OK):** `{"status": "ok", "state": "STOPPING"}`

#### `POST /api/home`
Homes the linear $Z$-rail carriage to $0.0\text{ mm}$.
* **Response (200 OK):** `{"status": "ok", "state": "HOMING"}`

#### `POST /api/preset`
Changes active scanning preset without starting a scan.
* **Request Body:** `{"preset": "FAST" | "STANDARD" | "HIGH_RES"}`
* **Response (200 OK):** `{"status": "ok", "preset": "HIGH_RES"}`

---

### Points & Coordinate Pipeline

#### `GET /api/points`
Returns all 3D points acquired during the current or most recent scan.
* **Response (200 OK):**
```json
{
  "points": [[12.4, -5.8, 1.0], [14.1, -2.1, 1.0]],
  "raw_samples": [[0.039, 154.2, 1.0]],
  "center_mm": 168.0,
  "status": { ... }
}
```

#### `POST /api/recenter`
Recalculates cartesian $(x, y, z)$ coordinates from cached raw polar measurements using a new center offset or tilt slope.
* **Request Body:**
```json
{
  "center_mm": 168.5,
  "z_tilt_slope": 0.0
}
```
* **Response (200 OK):**
```json
{
  "status": "ok",
  "center_mm": 168.5,
  "z_tilt_slope": 0.0,
  "points": [...],
  "count": 1420
}
```

#### `POST /api/mesh`
Triggers surface bilateral filtering and watertight binary STL triangulation.
* **Request Body:**
```json
{
  "smooth": true,
  "shape": "circle"
}
```
* **Response (200 OK):** `{"status": "ok", "info": "STL generated with 18,240 triangles"}`

---

### Calibration & Sensor API

#### `GET /api/calibration`
Retrieves current hardware axis and distance correction parameters.
* **Response (200 OK):**
```json
{
  "center_mm": 168.0,
  "min_mm": 20.0,
  "max_mm": 230.0,
  "z_tilt_slope": 0.0,
  "dist_table": [[50.2, 50.0], [81.5, 80.0], [110.2, 110.0]]
}
```

#### `POST /api/calibration`
Saves calibration updates atomically to `/var/lib/hyperion/calibration.json` (or `/opt/hyperion/calibration.json` fallback).
* **Request Body:**
```json
{
  "center_mm": 168.0,
  "z_tilt_slope": 0.0,
  "dist_table": [[50.2, 50.0], [81.5, 80.0], [110.2, 110.0]]
}
```

#### `POST /api/autocal`
Runs an automatic 1-revolution turntable calibration scan against a reference cylinder of known diameter.
* **Request Body:**
```json
{
  "known_diameter_mm": 50.0
}
```
* **Validation:** `known_diameter_mm` must be between `10.0` and `150.0` mm (rejects with `422 Unprocessable Entity`).
* **Response (200 OK):**
```json
{
  "ok": true,
  "center_old": 168.0,
  "center_new": 172.5,
  "center_mm": 172.5,
  "roundness_mm": 0.85,
  "summary": "Measured ring: suggested center 172.5 mm (previous 168.0 mm, RMS 0.85 mm)."
}
```
* **Error (409 Conflict):** If machine is currently scanning, processing, homing, or calibrating.

#### `GET /api/sensor/read`
Samples the VL53L0X sensor for calibration card wizards.
* **Response (200 OK):**
```json
{
  "mm": 80.2,
  "min": 79.8,
  "max": 80.5,
  "samples": 8
}
```
* **Error (409 Conflict):** If machine is currently scanning.
* **Error (503 Service Unavailable):** If target card is missing or out of optical range.

---

### Time Synchronization API

#### `GET /api/time`
Returns scanner system epoch and sync flag.
* **Response (200 OK):** `{"epoch": 1793952000.0, "synced": true}`

#### `POST /api/time`
Sets system clock from browser client using libc `clock_settime`.
* **Request Body:** `{"epoch_ms": 1793952000000.0, "force": false}`
* **Error (400 Bad Request):** If timestamp is older than `2026-01-01`.

---

### Scan Library API

#### `GET /api/scans`
Lists saved scans with retention countdown.
* **Response (200 OK):**
```json
{
  "retention_days": 10.0,
  "free_bytes": 4829104000,
  "scans": [
    {
      "name": "scan_20261106_120000",
      "formats": ["ply", "stl", "xyz"],
      "created": 1793952000.0,
      "size": 1542000,
      "days_left": 9.8
    }
  ]
}
```

#### `GET /api/scans/{name}/{fmt}`
Streams individual scan file (`.stl`, `.ply`, `.xyz`).
* **Path Traversal Guard:** Name is sanitized via `os.path.basename`. Returns `400` if traversal detected.

#### `DELETE /api/scans/{name}`
Deletes scan group across all formats. Requires authentication if configured.
* **Response (200 OK):** `{"deleted": 3, "scan": "scan_20261106_120000"}`
* **Error (400 Bad Request):** If traversal attempted.

---

## 3. WebSocket API (`ws://10.42.0.1/ws`)

Clients establish a full-duplex WebSocket connection for real-time telemetry streaming.

### Inbound Events (Scanner $\to$ Client)
1. **Telemetry Status Packet:**
```json
{
  "type": "status",
  "data": {
    "state": "SCANNING",
    "progress_pct": 24.5,
    "z_mm": 12.0,
    "theta_deg": 180.0,
    "point_count": 3920
  }
}
```
2. **Point Packet:**
```json
{
  "type": "point",
  "point": [14.2, -6.1, 12.0]
}
```
3. **Scan Reset Event:**
```json
{
  "type": "scan_reset"
}
```
