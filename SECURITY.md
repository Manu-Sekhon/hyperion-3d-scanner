# Security Policy — Hyperion 3D

## 1. Local Network Threat Model

Hyperion 3D is designed primarily as an offline embedded appliance broadcasting a direct Wi-Fi Access Point (`10.42.0.1/24`). While disconnected from the public internet, the local wireless segment constitutes the primary trust boundary.

### Threat Vectors & Countermeasures
* **Unauthorized Machine Manipulation:** In shared environments (makerspaces, labs), any device connected to the Wi-Fi AP could initiate scans or purge saved files. Mutating endpoints (`/api/time`, `/api/stop`, `DELETE /api/scans/*`, `/api/start`) support mandatory token/PIN authorization via `X-API-Token` and `X-Hyperion-PIN` headers.
* **Gateway Subnet Collision:** The Access Point uses `10.42.0.1/24` to avoid colliding with standard consumer router gateways (`10.0.0.1/24`, `192.168.1.1/24`).
* **Hardware Resource Exclusivity:** Software guards prevent simultaneous concurrent scan requests, rejecting overlaps with HTTP 409 Conflict.

---

## 2. Path Traversal & Filesystem Sanitization

Any endpoint accepting user-controlled path parameters (such as `GET /api/scans/{name}/{fmt}` or `DELETE /api/scans/{name}`) strictly sanitizes input:
* Input is decoded from URL encoding and stripped using `os.path.basename()`.
* Directory traversal tokens (`..`, `/`, `\`) trigger an immediate `400 Bad Request`.
* The resolved absolute path is checked with `Path.resolve().relative_to(scans_dir.resolve())` to ensure file operations remain within `/opt/hyperion/scans`.

---

## 3. Privilege Separation & Capability Bounding

* **Unprivileged Daemon:** The backend process runs under an isolated service user (`hyperion:hyperion`), not `root`.
* **Minimal Linux Capabilities:** Rather than running as superuser to bind port 80 or adjust time, the daemon is granted:
  * `CAP_NET_BIND_SERVICE`: Bind directly to low port 80.
  * `CAP_SYS_TIME`: Adjust kernel clock time via `clock_settime`.
* **Filesystem Isolation:** `ProtectSystem=full` mounts `/usr`, `/boot`, and `/etc` as read-only.
* **No Shell Execution for Time:** Setting system time utilizes direct libc `clock_settime(CLOCK_REALTIME)` system calls rather than spawning shell commands (`subprocess.Popen(["date", ...])`), completely eliminating shell injection vectors.

---

## 4. Reporting Security Vulnerabilities

To report a vulnerability or unexpected privilege escalation issue, please submit an issue or reach out through the project repository security advisory portal.
