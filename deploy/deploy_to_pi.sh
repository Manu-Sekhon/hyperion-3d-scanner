#!/usr/bin/env bash
#
# deploy_to_pi.sh - Safe Deployment Script for Hyperion 3D Scanner
#
# Usage:
#   ./deploy/deploy_to_pi.sh <user@host> [--go]
#
# Defaults to DRY RUN mode. Pass --go to execute changes.
# NEVER run directly against production without review.

set -euo pipefail

TARGET="${1:-}"
GO_FLAG=false

for arg in "$@"; do
    if [[ "$arg" == "--go" ]]; then
        GO_FLAG=true
    fi
done

if [[ -z "$TARGET" || "$TARGET" == "--go" ]]; then
    echo "Usage: $0 <user@host> [--go]"
    echo "  Dry-run by default. Pass --go to apply changes to target host."
    exit 1
fi

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT=$(python3 -c "import sys; sys.path.insert(0, '${PROJECT_ROOT}'); import config; print(config.PORT)" 2>/dev/null || echo 80)

# Extract host component for API health check
HOST="${TARGET##*@}"
TIMESTAMP="$(date +%Y%m%d_%H%M%S)"
BAK_DIR="/opt/hyperion.bak.${TIMESTAMP}"

echo "======================================================================"
echo " HYPERION 3D SCANNER SAFE DEPLOYMENT"
echo " Target : ${TARGET}"
echo " Port   : ${PORT} (from config.PORT)"
if [[ "$GO_FLAG" == true ]]; then
    echo " Mode   : LIVE RUN (--go active)"
else
    echo " Mode   : DRY RUN (no remote changes will be made)"
fi
echo "======================================================================"

run_cmd() {
    local desc="$1"
    shift
    if [[ "$GO_FLAG" == true ]]; then
        echo "[EXEC] ${desc}"
        "$@"
    else
        echo "[DRY-RUN] ${desc}: $*"
    fi
}

# -----------------------------------------------------------------------------
# 1. Pre-checks over SSH
# -----------------------------------------------------------------------------
echo ""
echo "[*] Step 1: Performing Pre-checks over SSH on ${TARGET}..."

# Check SSH connectivity and hyperion user
if ! ssh -o BatchMode=yes -o ConnectTimeout=8 "${TARGET}" "id hyperion" >/dev/null 2>&1; then
    echo "[-] ERROR: Failed to find 'hyperion' user or SSH connection failed to ${TARGET}."
    exit 1
fi
echo "  [+] User 'hyperion' exists on ${TARGET}."

# Check for enabled services (scanner.service and hyperion.service)
ENABLED_SERVICES=$(ssh -o BatchMode=yes -o ConnectTimeout=8 "${TARGET}" "systemctl list-unit-files --state=enabled 2>/dev/null | grep -E 'hyperion|scanner' || true")
echo "  [i] Enabled unit files matching hyperion|scanner:"
echo "${ENABLED_SERVICES:-      (none found)}"

SCANNER_ENABLED=false
HYPERION_ENABLED=false
if echo "$ENABLED_SERVICES" | grep -q "scanner.service"; then
    SCANNER_ENABLED=true
fi
if echo "$ENABLED_SERVICES" | grep -q "hyperion.service"; then
    HYPERION_ENABLED=true
fi

SERVICE_NAME="hyperion.service"
if [[ "$SCANNER_ENABLED" == true ]]; then
    echo "  [!] Legacy scanner.service detected; will migrate to canonical hyperion.service."
else
    echo "  [+] Managing canonical unit: ${SERVICE_NAME}"
fi

# Show directory permissions
echo "  [i] Current target directory state:"
ssh -o BatchMode=yes -o ConnectTimeout=8 "${TARGET}" "ls -ld /opt/hyperion /var/lib/hyperion /var/log/hyperion 2>/dev/null || true"

# -----------------------------------------------------------------------------
# 2. Deployment Steps
# -----------------------------------------------------------------------------
echo ""
echo "[*] Step 2: Deployment Execution..."

# Stop service
run_cmd "Stopping services (hyperion and legacy scanner)" \
    ssh "${TARGET}" "sudo systemctl stop hyperion.service scanner.service 2>/dev/null || true; sudo systemctl disable scanner.service 2>/dev/null || true"

# Create backup
run_cmd "Backing up /opt/hyperion to ${BAK_DIR}" \
    ssh "${TARGET}" "if [ -d /opt/hyperion ]; then sudo cp -a /opt/hyperion ${BAK_DIR}; fi"

# Prepare directories and permissions
run_cmd "Creating state and log directories" \
    ssh "${TARGET}" "sudo mkdir -p /var/lib/hyperion /var/log/hyperion /opt/hyperion/scans && sudo chown -R hyperion:hyperion /var/lib/hyperion /var/log/hyperion /opt/hyperion/scans"

# Rsync code (strictly excluding venv, git, scans, caches, calibration.json)
run_cmd "Syncing application codebase via rsync to /opt/hyperion/" \
    rsync -avz \
        --exclude='venv/' \
        --exclude='.git/' \
        --exclude='scans/' \
        --exclude='__pycache__/' \
        --exclude='*.pyc' \
        --exclude='calibration.json' \
        --exclude='.pytest_cache/' \
        "${PROJECT_ROOT}/" "${TARGET}:/opt/hyperion/"

run_cmd "Syncing application codebase to /opt/scanner_project/ (if present)" \
    ssh "${TARGET}" "if [ -d /opt/scanner_project ]; then sudo rsync -a --exclude='venv/' --exclude='.git/' --exclude='scans/' /opt/hyperion/ /opt/scanner_project/; fi"

# Install service file and reload systemd without enabling a second unit
run_cmd "Installing systemd unit file deploy/${SERVICE_NAME}" \
    ssh "${TARGET}" "sudo cp /opt/hyperion/deploy/${SERVICE_NAME} /etc/systemd/system/${SERVICE_NAME} && sudo systemctl daemon-reload && sudo systemctl enable ${SERVICE_NAME}"

# Start service
run_cmd "Starting ${SERVICE_NAME}" \
    ssh "${TARGET}" "sudo systemctl start ${SERVICE_NAME}"

# Wait up to 20 seconds for service to become active
if [[ "$GO_FLAG" == true ]]; then
    echo "[*] Waiting up to 20s for ${SERVICE_NAME} to become active..."
    ACTIVE=false
    for i in {1..20}; do
        if ssh "${TARGET}" "systemctl is-active --quiet ${SERVICE_NAME}"; then
            ACTIVE=true
            echo "  [+] Service is active after ${i}s."
            break
        fi
        sleep 1
    done

    if [[ "$ACTIVE" != true ]]; then
        echo "[-] Service failed to activate within 20s. Recent journal log:"
        ssh "${TARGET}" "journalctl -u ${SERVICE_NAME} -n 25 --no-pager || true"
        echo "[-] Aborting deployment post-checks."
        exit 1
    fi
else
    echo "[DRY-RUN] Would wait up to 20s for ${SERVICE_NAME} to activate."
fi

# -----------------------------------------------------------------------------
# 3. Post-checks via GET /api/status
# -----------------------------------------------------------------------------
echo ""
echo "[*] Step 3: Verifying Service Health via GET /api/status on port ${PORT}..."

if [[ "$GO_FLAG" == true ]]; then
    STATUS_URL="http://${HOST}:${PORT}/api/status"
    AUTH_HEADER=()
    TOKEN="${API_TOKEN:-${HYPERION_TOKEN:-}}"
    if [[ -n "$TOKEN" ]]; then
        AUTH_HEADER=(-H "X-API-Token: ${TOKEN}")
    fi

    STATUS_JSON=""
    for attempt in {1..10}; do
        if STATUS_JSON=$(curl -s -f -m 3 "${AUTH_HEADER[@]}" "${STATUS_URL}" 2>/dev/null); then
            break
        fi
        sleep 1
    done

    if [[ -z "$STATUS_JSON" ]]; then
        echo "[-] FAIL: Could not reach ${STATUS_URL}"
    else
        echo "  [+] Reached status endpoint. Parsing diagnostic fields:"
        python3 -c "
import json, sys
data = json.loads('''$STATUS_JSON''')

fields = [
    ('gain', lambda v: v is not None and 0.8 <= float(v) <= 1.2),
    ('offset_mm', lambda v: v is not None and -50.0 <= float(v) <= 50.0),
    ('correction_method', lambda v: v in ('gain/offset', 'table')),
    ('center_valid', lambda v: isinstance(v, bool)),
    ('calibration_writable', lambda v: v is True),
    ('cal_path', lambda v: bool(v)),
]

all_pass = True
for key, validator in fields:
    val = data.get(key)
    ok = validator(val)
    verdict = 'PASS' if ok else 'FAIL'
    if not ok:
        all_pass = False
    print(f'      {key:22}: {str(val):18} [{verdict}]')

if not all_pass:
    print('[-] One or more post-check validations failed.', file=sys.stderr)
"
    fi
else
    echo "[DRY-RUN] Would curl http://${HOST}:${PORT}/api/status and validate:"
    echo "          - gain, offset_mm, correction_method, center_valid, calibration_writable, cal_path"
fi

# -----------------------------------------------------------------------------
# 4. Manual Calibration Apply Command
# -----------------------------------------------------------------------------
echo ""
echo "======================================================================"
echo " IMPORTANT: Calibration was NOT automatically overwritten."
echo " To apply the fitted sensor calibration manually, execute on the Pi:"
echo "   sudo -u hyperion /opt/hyperion/venv/bin/python /opt/hyperion/tools/sensor_cal.py apply --gain 0.952912 --offset-mm -14.945"
echo "======================================================================"

# -----------------------------------------------------------------------------
# 5. Rollback Command
# -----------------------------------------------------------------------------
echo ""
echo "======================================================================"
echo " ROLLBACK INSTRUCTIONS (if needed):"
echo "   ssh ${TARGET} \"sudo systemctl stop ${SERVICE_NAME} && if [ ! -d ${BAK_DIR} ]; then echo 'Backup directory ${BAK_DIR} does not exist!'; exit 1; fi && FAILED_TS=\\\$(date +%Y%m%d_%H%M%S) && if [ -d /opt/hyperion ]; then sudo mv /opt/hyperion /opt/hyperion.failed.\\\${FAILED_TS}; fi && sudo mv ${BAK_DIR} /opt/hyperion && sudo systemctl start ${SERVICE_NAME}\""
echo "======================================================================"
