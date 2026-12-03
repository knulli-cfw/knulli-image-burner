"""Enumerate candidate target devices and mounted volumes for Linux and macOS."""

from __future__ import annotations

import glob
import json
import os
import plistlib
import re
import subprocess
import sys

_BLOCK_EXCLUDE_PREFIXES = ("loop", "ram")

# External drives bigger than this are hidden from the default device list:
# they are almost always data drives, and accidentally targeting one wipes it.
# The GUI "Show all" toggle / CLI --all flag lists them anyway.
MAX_DEFAULT_SIZE = 256 * 1024 ** 3  # 256 GiB


def raw_device_path(device):
    """macOS raw-access path: /dev/diskN -> /dev/rdiskN.

    The character device bypasses the block-device buffering layer, so bulk
    writes and verification reads reach the card directly (several times
    faster than /dev/diskN, the same trick dd scripts use). Partition form
    (diskN s1) maps too. Linux has no equivalent; the path is returned as-is.
    """
    if sys.platform == "darwin":
        m = re.match(r"^/dev/disk(\d+)(s\d+)?$", device)
        if m:
            return f"/dev/rdisk{m.group(1)}{m.group(2) or ''}"
    return device


def device_size(device):
    """Size in bytes of a block device.

    macOS cannot lseek a raw /dev/diskN to EOF (SEEK_END reports 0), so the
    size must come from diskutil; Linux exposes it via /sys/block/<name>/size.
    """
    if sys.platform == "darwin":
        identifier = device.split("/")[-1]  # disk15 or disk15s1
        info = _disk_info(identifier)
        if info.get("Size"):
            return int(info["Size"])
    name = device.split("/")[-1]
    try:
        with open(f"/sys/block/{name}/size") as fh:
            return int(fh.read().strip()) * 512
    except OSError:
        pass
    try:
        return os.stat(device).st_size
    except OSError:
        return 0


def mounted_paths():
    """Mount points currently in use, parsed from `mount` (portable to macOS)."""
    mounted = set()
    try:
        out = subprocess.run(["mount"], capture_output=True, text=True, check=True).stdout
    except Exception:
        return mounted
    for line in out.splitlines():
        # Linux: "/dev/sda1 on /mnt type ext4 (...)"
        # macOS: "/dev/disk15s1 on /Volumes/KNULLI (msdos, local, nodev)"
        m = re.match(r"^/dev/\S+ on (\S+)", line)
        if m:
            mounted.add(m.group(1))
    if not mounted:
        try:
            with open("/proc/mounts") as fh:
                for line in fh:
                    parts = line.split()
                    if len(parts) >= 2:
                        mounted.add(parts[1])
        except OSError:
            pass
    return mounted


def _mount_lines(mounts_path=None):
    """Raw mount lines from /proc/mounts (if given) or the `mount` command."""
    if mounts_path:
        try:
            with open(mounts_path) as fh:
                return fh.read().splitlines()
        except OSError:
            return []
    try:
        return subprocess.run(["mount"], capture_output=True, text=True,
                              check=True).stdout.splitlines()
    except Exception:
        return []


def mounted_devices_for(device, mounts_path=None):
    """(device, mount point) pairs for `device` and its partitions.

    Parses both Linux (/dev/sdb1 /mnt/card ext4 ...) and macOS
    (/dev/disk15s1 on /Volumes/KNULLI (msdos, ...)) mount formats.
    """
    out = []
    for line in _mount_lines(mounts_path):
        m = re.match(r"^(/dev/\S+) on (\S+)", line)  # macOS style
        if m:
            if m.group(1).startswith(device):
                out.append((m.group(1), m.group(2)))
            continue
        parts = line.split()
        if len(parts) >= 2 and parts[0].startswith("/dev/") and parts[0].startswith(device):
            out.append((parts[0], parts[1]))
    return out


def unmount_device(device):
    """Unmount `device` and all its partitions. macOS uses diskutil."""
    unmounted = []
    if not mounted_devices_for(device):
        return unmounted  # nothing to do; diskutil errors on unmounted disks
    if sys.platform == "darwin":
        mounts = mounted_devices_for(device)
        result = subprocess.run(["diskutil", "unmountDisk", device],
                                capture_output=True, text=True)
        if result.returncode == 0:
            return [mnt for _dev, mnt in mounts]
        # Individual unmounts as fallback.
        for dev, mnt in mounts:
            r = subprocess.run(["diskutil", "unmount", mnt],
                               capture_output=True, text=True)
            if r.returncode == 0:
                unmounted.append(mnt)
        return unmounted
    for dev, mnt in mounted_devices_for(device):
        try:
            subprocess.run(["umount", mnt], check=True, capture_output=True, text=True)
            unmounted.append(mnt)
        except subprocess.CalledProcessError:
            pass
    return unmounted


def list_linux_devices():
    """Candidate block devices: removable or MMC cards, not the system."""
    devices = []
    mounts = mounted_paths()
    for path in sorted(glob.glob("/sys/block/*/dev")):
        name = os.path.basename(os.path.dirname(path))
        if name.startswith(_BLOCK_EXCLUDE_PREFIXES):
            continue
        dev = f"/dev/{name}"
        if any(d == dev or d.startswith(dev) for d, _m in mounted_devices_for(dev)):
            continue
        removable = 0
        try:
            with open(os.path.join(os.path.dirname(path), "removable")) as fh:
                removable = int(fh.read().strip())
        except Exception:
            pass
        size = 0
        try:
            with open(os.path.join(os.path.dirname(path), "size")) as fh:
                size = int(fh.read().strip()) * 512
        except Exception:
            pass
        if (removable or name.startswith("mmcblk")) and size > 0:
            devices.append({"path": dev, "name": name, "size": size,
                            "removable": bool(removable)})
    return devices


def _disk_info(identifier):
    result = subprocess.run(["diskutil", "info", "-plist", f"/dev/{identifier}"],
                            capture_output=True)
    if result.returncode != 0:
        return {}
    try:
        return plistlib.loads(result.stdout)
    except Exception:
        return {}


def list_macos_devices():
    """External/SD disks via diskutil.

    `diskutil list -json` is not available on recent macOS versions ("Could
    not find disk for -json"), so plist output is parsed. Synthetic APFS
    containers and mounted disk images are excluded.
    """
    try:
        result = subprocess.run(["diskutil", "list", "-plist"],
                                capture_output=True, check=True)
        data = plistlib.loads(result.stdout)
    except Exception:
        return []
    devices = []
    for disk in data.get("AllDisksAndPartitions", []):
        identifier = disk.get("DeviceIdentifier", "")
        if disk.get("OSInternal") or "APFSContainer" in str(disk.get("Content", "")):
            continue
        info = _disk_info(identifier)
        removable = bool(info.get("Removable") or info.get("Ejectable"))
        external = bool(info.get("ExternalPhysicalDisk")) or not info.get("Internal", False)
        protocol = str(info.get("BusProtocol", "")).lower()
        media = str(info.get("MediaName", "")).lower()
        is_sd = "sd" in protocol or "card" in protocol or "card" in media
        if info.get("SystemImage") or "disk image" in protocol or "disk image" in media:
            continue
        if not (removable or external or is_sd):
            continue
        size = int(disk.get("Size") or info.get("Size") or 0)
        if size == 0:
            continue
        name = info.get("MediaName") or info.get("VolumeName") or identifier
        devices.append({
            "path": f"/dev/{identifier}",
            "name": name,
            "size": size,
            "removable": removable or is_sd,
        })
    return devices


def list_windows_devices():
    """Removable physical disks via PowerShell Get-Disk."""
    ps = (
        "Get-Disk | Where-Object { $_.Removable -or $_.Type -eq 'Removable' } | "
        "Select-Object Number, Size, FriendlyName, Removable | ConvertTo-Json"
    )
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            check=True, capture_output=True, text=True,
        ).stdout
        data = json.loads(out)
        if isinstance(data, dict):
            data = [data]
        return [
            {
                "path": f"\\\\.\\PhysicalDisk{d['Number']}",
                "name": d.get("FriendlyName") or f"Disk {d['Number']}",
                "size": int(d.get("Size", 0)),
                "removable": bool(d.get("Removable")),
            }
            for d in data
        ]
    except Exception:
        return []


def list_devices(show_all=False):
    """Candidate target devices.

    By default, external drives larger than MAX_DEFAULT_SIZE (256 GB) are
    excluded even if macOS reports them as "removable" — external NVMe/SSD
    enclosures do that. Pass show_all=True (GUI toggle / CLI --all) to list
    them as well.
    """
    if sys.platform.startswith("linux"):
        devices = list_linux_devices()
    elif sys.platform == "darwin":
        devices = list_macos_devices()
    elif os.name == "nt":
        devices = list_windows_devices()
    else:
        devices = []
    if not show_all:
        devices = [d for d in devices if d["size"] <= MAX_DEFAULT_SIZE]
    return devices
