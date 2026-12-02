#!/usr/bin/env python3
"""
Syncs the updated Hyperion 3D scanner codebase directly into the master OS image:
/home/sekhon/Documents/scanner 3d/2026-10-06-raspios-trixie-arm64-lite.img

Targets both appliance installations inside partition 2 (offset=545259520):
  1. /opt/scanner_project (root:root, uid=0, gid=0)
  2. /opt/hyperion (pi:pi, uid=1000, gid=1000)
"""

import hashlib
import os
import subprocess
import sys
from pathlib import Path

IMG_PATH = "/home/sekhon/Documents/scanner 3d/2026-10-06-raspios-trixie-arm64-lite.img"
PART2_OFFSET = 545259520
TARGET_DEVICE = f"{IMG_PATH}?offset={PART2_OFFSET}"

HYPERION_UID = 995
HYPERION_GID = 995

SOURCE_ROOT = Path("/home/sekhon/scanner_project")
IGNORE_DIRS = {".git", "__pycache__", "venv", ".pytest_cache", ".ruff_cache"}

TARGET_INSTALLS = [
    {"prefix": "opt/scanner_project", "uid": 0, "gid": 0},
    {"prefix": "opt/hyperion", "uid": 1000, "gid": 1000},
]


def get_all_sync_files() -> list[str]:
    files_list = []
    for root, dirs, files in os.walk(SOURCE_ROOT):
        dirs[:] = [d for d in dirs if d not in IGNORE_DIRS]
        for f in sorted(files):
            if (
                f.endswith(".pyc")
                or f.endswith(".tmp")
                or f.endswith("~")
                or f.endswith(".log")
                or f == "scanner_crash.log"
            ):
                continue
            rel = os.path.relpath(os.path.join(root, f), SOURCE_ROOT)
            files_list.append(rel)
    return files_list


def get_required_subdirs(files_list: list[str]) -> list[str]:
    dirs_needed = set()
    for rel in files_list:
        p = Path(rel)
        for parent in p.parents:
            if str(parent) != ".":
                dirs_needed.add(str(parent))
    return sorted(dirs_needed, key=lambda d: len(Path(d).parts))


def run_debugfs(cmds: list[str]) -> tuple[int, str, str]:
    input_str = "\n".join(cmds) + "\n"
    res = subprocess.run(
        ["debugfs", "-w", "-f", "-", TARGET_DEVICE],
        input=input_str,
        text=True,
        capture_output=True,
    )
    return res.returncode, res.stdout, res.stderr


def get_existing_dir_files(remote_dir: str) -> list[str]:
    _, stdout, _ = run_debugfs([f"ls -l {remote_dir}"])
    files = []
    for line in stdout.splitlines():
        parts = line.strip().split()
        if len(parts) >= 8:
            name = parts[-1]
            if name not in (".", ".."):
                files.append(name)
    return files


def sync_appliance() -> list[str]:
    print(f"[*] Preparing sync to {IMG_PATH} (partition 2 offset {PART2_OFFSET})...")
    if not os.path.isfile(IMG_PATH):
        print(f"[-] Error: Image file not found: {IMG_PATH}")
        sys.exit(1)

    all_files = get_all_sync_files()
    subdirs = get_required_subdirs(all_files)
    print(f"[*] Discovered {len(all_files)} files across {len(subdirs)} subdirectories to synchronize.")

    all_cmds = []

    # Ensure /var/lib/hyperion, /var/lib/hyperion/scans, and /var/log/hyperion exist for runtime calibration, scans & logging
    for var_dir in ["var/lib/hyperion", "var/lib/hyperion/scans", "var/log/hyperion"]:
        all_cmds.append(f"mkdir {var_dir}")
        all_cmds.append(f"sif {var_dir} mode 040775")
        all_cmds.append(f"sif {var_dir} uid {HYPERION_UID}")
        all_cmds.append(f"sif {var_dir} gid {HYPERION_GID}")

    # Sync runtime calibration.json to /var/lib/hyperion/calibration.json
    cal_src = SOURCE_ROOT / "calibration.json"
    if cal_src.is_file():
        all_cmds.append("rm var/lib/hyperion/calibration.json")
        all_cmds.append(f"write {cal_src} var/lib/hyperion/calibration.json")
        all_cmds.append("sif var/lib/hyperion/calibration.json mode 0100664")
        all_cmds.append(f"sif var/lib/hyperion/calibration.json uid {HYPERION_UID}")
        all_cmds.append(f"sif var/lib/hyperion/calibration.json gid {HYPERION_GID}")

    # Sync runtime shape_ai_memory.json to /var/lib/hyperion/shape_ai_memory.json
    mem_src = SOURCE_ROOT / "scans" / "shape_ai_memory.json"
    if mem_src.is_file():
        all_cmds.append("rm var/lib/hyperion/shape_ai_memory.json")
        all_cmds.append(f"write {mem_src} var/lib/hyperion/shape_ai_memory.json")
        all_cmds.append("sif var/lib/hyperion/shape_ai_memory.json mode 0100664")
        all_cmds.append(f"sif var/lib/hyperion/shape_ai_memory.json uid {HYPERION_UID}")
        all_cmds.append(f"sif var/lib/hyperion/shape_ai_memory.json gid {HYPERION_GID}")

    # Add sudoers rule for hyperion user to allow clean system poweroff
    sudoers_tmp = Path("/tmp/020_hyperion-nopasswd")
    sudoers_tmp.write_text(
        "hyperion ALL=(ALL) NOPASSWD: /sbin/poweroff, /usr/sbin/poweroff, "
        "/bin/systemctl poweroff *, /usr/bin/systemctl poweroff *, "
        "/sbin/shutdown, /usr/sbin/shutdown\n"
    )
    all_cmds.append("rm etc/sudoers.d/020_hyperion-nopasswd")
    all_cmds.append(f"write {sudoers_tmp} etc/sudoers.d/020_hyperion-nopasswd")
    all_cmds.append("sif etc/sudoers.d/020_hyperion-nopasswd mode 0100440")
    all_cmds.append("sif etc/sudoers.d/020_hyperion-nopasswd uid 0")
    all_cmds.append("sif etc/sudoers.d/020_hyperion-nopasswd gid 0")

    for inst in TARGET_INSTALLS:
        prefix = inst["prefix"]
        uid = inst["uid"]
        gid = inst["gid"]
        print(f"[*] Generating debugfs batch for /{prefix} (uid={uid}, gid={gid})...")

        # Ensure all subdirectories exist with correct permissions
        for sd in subdirs:
            target_dir = f"{prefix}/{sd}"
            all_cmds.append(f"mkdir {target_dir}")
            all_cmds.append(f"sif {target_dir} mode 040775")
            all_cmds.append(f"sif {target_dir} uid {uid}")
            all_cmds.append(f"sif {target_dir} gid {gid}")

        # Ensure scans directory exists
        scans_dir = f"{prefix}/scans"
        scans_uid = HYPERION_UID if prefix == "opt/hyperion" else uid
        scans_gid = HYPERION_GID if prefix == "opt/hyperion" else gid
        all_cmds.append(f"mkdir {scans_dir}")
        all_cmds.append(f"sif {scans_dir} mode 040775")
        all_cmds.append(f"sif {scans_dir} uid {scans_uid}")
        all_cmds.append(f"sif {scans_dir} gid {scans_gid}")

        for rel_path in all_files:
            src_file = SOURCE_ROOT / rel_path
            if not src_file.is_file():
                print(f"    [-] Warning: Source file does not exist, skipping: {src_file}")
                continue

            dest_path = f"{prefix}/{rel_path}"
            mode = (
                "0100755"
                if (
                    rel_path.endswith(".sh")
                    or rel_path.startswith("scripts/")
                    or rel_path.startswith("deploy/test_")
                    or rel_path.startswith("deploy/cleanup_")
                )
                else "0100664"
                if rel_path.startswith("scans/")
                else "0100644"
            )

            file_uid = HYPERION_UID if (prefix == "opt/hyperion" and rel_path.startswith("scans/")) else uid
            file_gid = HYPERION_GID if (prefix == "opt/hyperion" and rel_path.startswith("scans/")) else gid

            # Remove existing file if present, then write new contents and set attributes
            all_cmds.append(f"rm {dest_path}")
            all_cmds.append(f"write {src_file} {dest_path}")
            all_cmds.append(f"sif {dest_path} mode {mode}")
            all_cmds.append(f"sif {dest_path} uid {file_uid}")
            all_cmds.append(f"sif {dest_path} gid {file_gid}")

    # Recursively fix uid/gid/mode of existing files in opt/hyperion/scans and var/lib/hyperion
    for fn in get_existing_dir_files("opt/hyperion/scans"):
        all_cmds.append(f"sif opt/hyperion/scans/{fn} uid {HYPERION_UID}")
        all_cmds.append(f"sif opt/hyperion/scans/{fn} gid {HYPERION_GID}")
        all_cmds.append(f"sif opt/hyperion/scans/{fn} mode 0100664")
    all_cmds.append(f"sif opt/hyperion/scans uid {HYPERION_UID}")
    all_cmds.append(f"sif opt/hyperion/scans gid {HYPERION_GID}")
    all_cmds.append("sif opt/hyperion/scans mode 040775")

    for fn in get_existing_dir_files("var/lib/hyperion"):
        all_cmds.append(f"sif var/lib/hyperion/{fn} uid {HYPERION_UID}")
        all_cmds.append(f"sif var/lib/hyperion/{fn} gid {HYPERION_GID}")

    for fn in get_existing_dir_files("var/lib/hyperion/scans"):
        all_cmds.append(f"sif var/lib/hyperion/scans/{fn} uid {HYPERION_UID}")
        all_cmds.append(f"sif var/lib/hyperion/scans/{fn} gid {HYPERION_GID}")
        all_cmds.append(f"sif var/lib/hyperion/scans/{fn} mode 0100664")
    all_cmds.append(f"sif var/lib/hyperion/scans uid {HYPERION_UID}")
    all_cmds.append(f"sif var/lib/hyperion/scans gid {HYPERION_GID}")
    all_cmds.append("sif var/lib/hyperion/scans mode 040775")

    # Synchronize systemd service unit files into /etc/systemd/system/
    for srv in ["scanner.service", "hyperion.service"]:
        src_srv = SOURCE_ROOT / "deploy" / srv
        if src_srv.is_file():
            dest_srv = f"etc/systemd/system/{srv}"
            all_cmds.append(f"rm {dest_srv}")
            all_cmds.append(f"write {src_srv} {dest_srv}")
            all_cmds.append(f"sif {dest_srv} mode 0100644")
            all_cmds.append(f"sif {dest_srv} uid 0")
            all_cmds.append(f"sif {dest_srv} gid 0")

    print(f"[*] Executing {len(all_cmds)} debugfs operations...")
    code, stdout, stderr = run_debugfs(all_cmds)

    # Filter out expected non-fatal messages like "File not found by ext2_lookup" from rm
    errors = [
        line for line in (stdout + "\n" + stderr).splitlines()
        if ("error" in line.lower() or "bad" in line.lower() or "corrupt" in line.lower())
        and "file not found" not in line.lower()
    ]

    if errors:
        print("[-] Errors encountered during debugfs execution:")
        for err in errors[:10]:
            print(f"    {err}")
    else:
        print("[+] All debugfs write operations executed successfully!")

    return all_files


def verify_sync(all_files: list[str]) -> None:
    print("\n[*] Verifying synchronized files in master image via sha256 checksums...")
    match_count = 0
    mismatch_count = 0

    files_to_verify: list[tuple[Path, str]] = []

    for inst in TARGET_INSTALLS:
        prefix = inst["prefix"]
        for rel in all_files:
            src = SOURCE_ROOT / rel
            if src.is_file():
                files_to_verify.append((src, f"{prefix}/{rel}"))

    for srv in ["scanner.service", "hyperion.service"]:
        src_srv = SOURCE_ROOT / "deploy" / srv
        if src_srv.is_file():
            files_to_verify.append((src_srv, f"etc/systemd/system/{srv}"))

    cal_src = SOURCE_ROOT / "calibration.json"
    if cal_src.is_file():
        files_to_verify.append((cal_src, "var/lib/hyperion/calibration.json"))

    mem_src = SOURCE_ROOT / "scans" / "shape_ai_memory.json"
    if mem_src.is_file():
        files_to_verify.append((mem_src, "var/lib/hyperion/shape_ai_memory.json"))

    sudoers_src = Path("/tmp/020_hyperion-nopasswd")
    if sudoers_src.is_file():
        files_to_verify.append((sudoers_src, "etc/sudoers.d/020_hyperion-nopasswd"))

    for local_path, dest_path in files_to_verify:
        local_hash = hashlib.sha256(local_path.read_bytes()).hexdigest()
        proc = subprocess.run(
            ["debugfs", "-R", f"cat {dest_path}", TARGET_DEVICE],
            capture_output=True,
        )
        img_hash = hashlib.sha256(proc.stdout).hexdigest()
        if local_hash == img_hash:
            match_count += 1
            print(f"    [MATCH] {dest_path}: sha256={local_hash[:16]}...")
        else:
            mismatch_count += 1
            print(f"    [MISMATCH] {dest_path}: local={local_hash} vs image={img_hash}")

    print(
        f"\n[+] Checksum verification finished: {match_count} MATCH, {mismatch_count} MISMATCH "
        f"(Total: {len(files_to_verify)})"
    )
    if mismatch_count > 0:
        print(f"[-] ERROR: {mismatch_count} files mismatched!")
        sys.exit(1)

    print("\n[*] Verifying /var/lib/hyperion/scans directory ownership & permissions...")
    stat_proc = subprocess.run(
        ["debugfs", "-R", "stat var/lib/hyperion/scans", TARGET_DEVICE],
        capture_output=True,
        text=True,
    )
    print(stat_proc.stdout.strip())

    print("\n[*] Running filesystem integrity check & block reconciliation (e2fsck)...")
    subprocess.run(
        ["e2fsck", "-y", "-f", TARGET_DEVICE],
        capture_output=True,
        text=True,
    )
    fsck = subprocess.run(
        ["e2fsck", "-n", "-f", TARGET_DEVICE],
        capture_output=True,
        text=True,
    )
    if fsck.returncode == 0:
        print("[+] Filesystem clean! e2fsck passed without errors:")
        for line in fsck.stdout.splitlines()[-3:]:
            print(f"    {line}")
    else:
        print(f"[-] e2fsck returned code {fsck.returncode}:")
        print(fsck.stdout)
        print(fsck.stderr)
        sys.exit(1)


if __name__ == "__main__":
    synced_files = sync_appliance()
    verify_sync(synced_files)
