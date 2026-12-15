"""Enumerate candidate target devices and mounted volumes for Linux, macOS and
Windows."""

from __future__ import annotations

import glob
import json
import os
import plistlib
import re
import subprocess

from .platform import is_linux, is_macos, is_windows
from .rawio import (
    disk_geometry,
    is_block_device,
    lock_and_dismount,
    lock_volume,
    probe_write_denied,
    refresh_disk_properties,
    release_volume,
)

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
    if is_macos():
        m = re.match(r"^/dev/disk(\d+)(s\d+)?$", device)
        if m:
            return f"/dev/rdisk{m.group(1)}{m.group(2) or ''}"
    return device


def device_size(device):
    """Size in bytes of a block device.

    macOS cannot lseek a raw /dev/diskN to EOF (SEEK_END reports 0), so the
    size must come from diskutil; Linux exposes it via /sys/block/<name>/size.
    Windows cannot lseek `\\\\.\\PhysicalDriveN` either, and opening the drive at
    all needs administrator rights, so `Get-Disk` is the reliable unprivileged
    source (the IOCTL is tried first because it is instant when we are already
    elevated).
    """
    if is_macos():
        identifier = device.split("/")[-1]  # disk15 or disk15s1
        info = _disk_info(identifier)
        if info.get("Size"):
            return int(info["Size"])
    if is_windows() and device.startswith("\\\\.\\"):
        size, _sector = disk_geometry(device)
        if size:
            return size
        number = windows_disk_number(device)
        if number is None:
            return 0
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 f"(Get-Disk -Number {number}).Size"],
                capture_output=True, text=True, check=True,
            ).stdout
            return int(out.strip())
        except Exception:
            return 0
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


def powershell_json(script):
    """Run a PowerShell script that ends in ConvertTo-Json and return a list."""
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            check=True, capture_output=True, text=True,
        ).stdout
    except Exception:
        return []
    out = out.strip()
    if not out or out == "null":
        return []
    try:
        data = json.loads(out)
    except ValueError:
        return []
    return [data] if isinstance(data, dict) else data


def powershell_lines(script):
    """Run a PowerShell script and return its stdout as stripped lines."""
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            check=True, capture_output=True, text=True,
        ).stdout
    except Exception:
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


def windows_disk_number(device):
    """Disk number from a `\\\\.\\PhysicalDriveN` path."""
    m = re.search(r"PhysicalDrive(\d+)", device)
    return int(m.group(1)) if m else None


def windows_mounts(device):
    """(device, drive letter) pairs for the partitions of a physical drive.

    Windows does not have `/proc/mounts`; a partition is "mounted" for the user
    as soon as it has a drive letter.
    """
    number = windows_disk_number(device)
    if number is None:
        return []
    rows = powershell_json(
        f"Get-Partition -DiskNumber {number} | "
        "Where-Object { $_.DriveLetter } | "
        "Select-Object DiskNumber, DriveLetter | ConvertTo-Json"
    )
    return [
        (device, str(row["DriveLetter"]) + ":")
        for row in rows
        if row.get("DriveLetter")
    ]


def partition_info(number):
    """[{Number, Offset, Size, DriveLetter}] for every partition of a disk.

    `Get-Partition` is the authority on what the mount manager actually has: a
    partition with no drive letter reports `DriveLetter` as 0 or null.
    """
    rows = powershell_json(
        f"Get-Partition -DiskNumber {number} | Select-Object Number, Offset, Size, "
        "DriveLetter | ConvertTo-Json -Compress"
    )
    return [row for row in rows if isinstance(row, dict)]


def partition_volumes(number):
    """[(label, path)] for every volume on the partitions of one physical disk.

    `path` is what `CreateFileW` needs to get a volume handle: the
    `\\\\?\\Volume{GUID}` name *without* its trailing backslash (with the
    backslash it names the root directory and the open fails with
    ERROR_PATH_NOT_FOUND). A partition without a volume GUID but with a drive
    letter falls back to `\\\\.\\X:`. `label` is the drive letter when there is
    one, for the log.

    Nothing is assigned or removed: adding or dropping access paths is a
    change to the disk's configuration that Windows can answer by rewriting the
    partition table, so the burner never does it.
    """
    rows = powershell_json(
        f"Get-Partition -DiskNumber {number} | Select-Object PartitionNumber, "
        "Offset, Size, DriveLetter, AccessPaths | ConvertTo-Json -Compress"
    )
    volumes = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        letter = str(row.get("DriveLetter") or "").strip()[:1]
        paths = row.get("AccessPaths") or []
        if isinstance(paths, str):
            paths = [paths]
        guid = next((p.rstrip("\\") for p in paths
                     if str(p).startswith("\\\\?\\Volume{")), None)
        if guid:
            label = f"{letter}:" if letter else guid[4:].split("-")[0] + "}"
            volumes.append((label, guid))
        elif letter:
            volumes.append((f"{letter}:", f"\\\\.\\{letter}:"))
    return volumes


# Handles of the volumes we have locked, keyed by (disk number, volume path),
# with the label used in the log. They have to stay open for the whole write:
# closing one releases the lock and lets the OS mount the volume again.
_LOCKED_VOLUMES = {}


def blocked_windows_ranges(device):
    """Partitions of `device` whose sectors Windows still refuses to write.

    Returns [(offset, size)] for every partition that is still mounted: a raw
    write overlapping a mounted volume fails with ERROR_ACCESS_DENIED, so these
    ranges are where a flash would stop.
    """
    number = windows_disk_number(device)
    if number is None:
        return []
    return [(row["Offset"], row["Size"]) for row in partition_info(number)
            if row.get("Offset") is not None and probe_write_denied(device, row["Offset"])]


def unmount_windows_device(device, passes=3):
    """Take the target disk's volumes offline.

    Windows refuses a raw write to `\\\\.\\PhysicalDriveN` for every sector that
    lies inside a *mounted* volume (ERROR_ACCESS_DENIED), and a card in a reader
    has its volumes mounted even when no drive letter is assigned. So every
    volume of the selected disk (and only that disk, requirement 10) gets
    FSCTL_LOCK_VOLUME + FSCTL_DISMOUNT_VOLUME through its `\\\\?\\Volume{GUID}`
    handle, and the handles stay open until the write is finished.

    No drive letters are added or removed: the disk's partition configuration
    is never touched, so Windows has no reason to rewrite the partition table.

    The passes are not paranoia: a card whose partition table is stale shows up
    as one big pseudo-partition, and dismounting that makes the mount manager
    re-read the GPT and mount the real FAT volume - which then blocks writes
    again. So the disk is re-enumerated until nothing is write-blocked.

    Needs administrator rights; returns the labels of the volumes taken offline.
    """
    number = windows_disk_number(device)
    if number is None:
        return []
    released = []
    for _pass in range(passes):
        for label, path in partition_volumes(number):
            if (number, path) in _LOCKED_VOLUMES:
                continue
            handle = lock_volume(path)
            if handle is None:
                # Best effort: the volume may still be dismountable without the
                # long-lived handle (read-only media, or the FS is already offline).
                if lock_and_dismount(path):
                    released.append(label)
                continue
            _LOCKED_VOLUMES[(number, path)] = (handle, label)
            released.append(label)
        if not blocked_windows_ranges(device):
            break
    return released


def release_windows_volumes(device):
    """Undo what `unmount_windows_device` did: unlock and close the volume
    handles, and let Windows re-read the partition table we just wrote.
    """
    number = windows_disk_number(device)
    if number is None:
        return []
    dropped = []
    for (disk, path), (handle, label) in list(_LOCKED_VOLUMES.items()):
        if disk != number:
            continue
        release_volume(handle)
        del _LOCKED_VOLUMES[(disk, path)]
        dropped.append(label)
    refresh_disk_properties(device)
    return dropped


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
    (/dev/disk15s1 on /Volumes/KNULLI (msdos, ...)) mount formats. On Windows a
    partition counts as mounted when it carries a drive letter.
    """
    if mounts_path is None and is_windows() and device.startswith("\\\\.\\"):
        return windows_mounts(device)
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
    """Unmount `device` and all its partitions. macOS uses diskutil, Windows
    removes the drive letters and dismounts the volumes."""
    if is_windows() and device.startswith("\\\\.\\"):
        return unmount_windows_device(device)
    unmounted = []
    if not mounted_devices_for(device):
        return unmounted  # nothing to do; diskutil errors on unmounted disks
    if is_macos():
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


# PowerShell's Where-Object has no `not` operator (`-not` / `!` do exist), so
# writing `{ not $_.IsSystem }` is a parse error that makes the pipeline return
# nothing and the GUI silently report "no card found".
#
# `MSFT_Disk` has no `Removable` property, but `Win32_DiskDrive` does report a
# MediaType ("Removable Media" for a card, "Fixed hard disk media" for an
# internal drive). A card in a USB reader reports BusType USB, so MediaType is
# the only reliable way to tell an SD card from an external USB SSD.
GET_DISK_SCRIPT = (
    "$media = @{}; "
    "Get-CimInstance Win32_DiskDrive | ForEach-Object { "
    "$media[[int]($_.DeviceID -replace '.*PHYSICALDRIVE', '')] = $_.MediaType }; "
    "Get-Disk | Where-Object { -not $_.IsSystem -and -not $_.IsBoot -and "
    "-not $_.IsOffline -and -not $_.IsReadOnly -and $_.Size -gt 0 } | "
    "ForEach-Object { [PSCustomObject]@{ Number = $_.Number; Size = $_.Size; "
    "FriendlyName = $_.FriendlyName; BusType = $_.BusType; "
    "MediaType = $media[[int]$_.Number] } } | ConvertTo-Json"
)

# The GUI poll folds the mount lookup into the disk query: one powershell.exe
# start per scan instead of 1 + N (every start costs a few hundred ms and the
# repeated spawns are what made the UI feel laggy on Windows). The partition
# rows are read-only and joined by DiskNumber in Python — no disk
# configuration is touched, and disks that are not candidates are simply
# ignored. -Depth 4: PowerShell 5.1's ConvertTo-Json defaults to depth 2,
# which would truncate the nested disk/partition objects.
GET_DISK_MOUNTS_SCRIPT = (
    "$media = @{}; "
    "Get-CimInstance Win32_DiskDrive | ForEach-Object { "
    "$media[[int]($_.DeviceID -replace '.*PHYSICALDRIVE', '')] = $_.MediaType }; "
    "$disks = @(Get-Disk | Where-Object { -not $_.IsSystem -and -not $_.IsBoot -and "
    "-not $_.IsOffline -and -not $_.IsReadOnly -and $_.Size -gt 0 } | "
    "ForEach-Object { [PSCustomObject]@{ Number = $_.Number; Size = $_.Size; "
    "FriendlyName = $_.FriendlyName; BusType = $_.BusType; "
    "MediaType = $media[[int]$_.Number] } }); "
    "$parts = @(Get-Partition | Where-Object { $_.DriveLetter } | "
    "Select-Object DiskNumber, DriveLetter); "
    "[PSCustomObject]@{ Disks = $disks; Partitions = $parts } | "
    "ConvertTo-Json -Depth 4"
)


# Windows names a cheap card reader after its chipset, which is useless in a
# target list: "Generic MassStorageClass" is the SD card, "USB" is anything
# plugged in. Fall back to a plain, readable name in that case.
GENERIC_DEVICE_NAMES = (
    "generic", "massstorage", "mass storage", "storage class", "usb disk",
    "external hard disk", "block device",
)


def device_label(device):
    """The name the GUI and CLI show for a device.

    Vendor names ("SanDisk Ultra", "Realtek card reader") stay as they are;
    generic strings like "Generic MassStorageClass" become "External Drive".
    """
    name = (device.get("raw_name") or device.get("name") or "").strip()
    low = name.lower()
    if not name or low in ("sd", "mmc", "usb") or any(g in low for g in GENERIC_DEVICE_NAMES):
        return "External Drive"
    return name


def windows_disk_info(device):
    """Number/BusType/MediaType/flags for one `\\\\.\\PhysicalDriveN` path."""
    number = windows_disk_number(device)
    if number is None:
        return {}
    rows = powershell_json(
        f"Get-Disk -Number {number} | "
        "Select-Object Number, Size, FriendlyName, BusType, IsSystem, IsBoot, "
        "IsOffline, IsReadOnly | ConvertTo-Json"
    )
    return rows[0] if rows else {}


def is_internal_device(device):
    """True for a disk the burner must never write to.

    Windows has no `Removable` flag on `MSFT_Disk`, so the safe rule is: the
    disk must be attached over SD, MMC or USB, must not be the system or boot
    disk, and must not be offline or read-only. Anything else (NVMe, SATA,
    internal PCIe) is the machine's own storage. Only ever consulted for
    `\\\\.\\PhysicalDriveN` targets; Unix block devices are filtered by their
    own enumerators instead.
    """
    if not device.startswith("\\\\.\\"):
        return False
    info = windows_disk_info(device)
    if not info:
        return True
    if info.get("IsSystem") or info.get("IsBoot"):
        return True
    if info.get("IsOffline") or info.get("IsReadOnly"):
        return True
    return info.get("BusType") not in ("SD", "MMC", "USB")


def list_windows_devices(with_mounts=False):
    r"""Candidate physical disks via PowerShell `Get-Disk`.

    Three things the first version got wrong:

      * `MSFT_Disk` has no `Removable` property, so filtering on it returns an
        empty list and the GUI always says "no target card". `BusType` is the
        field that actually identifies cards: SD (12), MMC (13), USB (7).
      * The Win32 name for a whole physical disk is `\\.\PhysicalDrive<N>`, not
        `\\.\PhysicalDisk<N>`; the latter is never created by the system, so
        opening it fails with FileNotFoundError. `Get-Disk`'s `Path` property is
        the device-instance path, which is not openable as a raw disk either, so
        the number is used to build the canonical path.
      * A card in a USB reader reports `BusType USB`, the same as an external
        USB drive, so `MediaType` from WMI is used to tell them apart.

    System/boot/offline/read-only disks are dropped in PowerShell *and* again in
    Python: an accidental flash of the machine's own drive is unrecoverable.

    `with_mounts=True` folds the mount lookup into the same single PowerShell
    pass (used by the GUI's background scan): every device dict then carries a
    "mounts" list of (device, drive-letter) pairs — exactly what
    `windows_mounts` would return for that disk, but without its own query.
    """
    if with_mounts:
        combined = powershell_json(GET_DISK_MOUNTS_SCRIPT)
        combined = combined[0] if combined else {}
        disks = combined.get("Disks") or []
        partitions = combined.get("Partitions") or []
        # PowerShell serialises single-element arrays as bare objects
        if isinstance(disks, dict):
            disks = [disks]
        if isinstance(partitions, dict):
            partitions = [partitions]
        letters = {}
        for row in partitions:
            if not isinstance(row, dict):
                continue
            letter = str(row.get("DriveLetter") or "").strip()
            number = row.get("DiskNumber")
            if letter and number is not None:
                letters.setdefault(int(number), []).append(letter)
    else:
        disks = powershell_json(GET_DISK_SCRIPT)
        letters = {}
    devices = []
    for d in disks:
        number = d.get("Number")
        if number is None:
            continue
        if d.get("IsSystem") or d.get("IsBoot") or d.get("IsOffline") or d.get("IsReadOnly"):
            continue
        bus = d.get("BusType")
        if bus not in ("SD", "MMC", "USB"):
            continue
        media = (d.get("MediaType") or "").lower()
        try:
            size = int(d.get("Size") or 0)
        except (TypeError, ValueError):
            size = 0
        if size <= 0:
            continue
        removable = bus in ("SD", "MMC") or "removable" in media
        friendly = d.get("FriendlyName") or f"Disk {number}"
        device = {
            "path": f"\\\\.\\PhysicalDrive{number}",
            "name": friendly,
            "label": device_label({"raw_name": friendly}),
            "size": size,
            "removable": removable,
            "bus": bus,
            # "USB drive" (an external SSD/HDD in an enclosure) versus "USB card"
            # (a real SD card in a reader): only the latter is a knulli target.
            "kind": f"{bus} card" if removable else f"{bus} drive",
        }
        if with_mounts:
            device["mounts"] = [(device["path"], f"{letter}:")
                                for letter in letters.get(number, [])]
        devices.append(device)
    return devices


def list_devices(show_all=False, with_mounts=False):
    """Candidate target devices.

    By default, external drives larger than MAX_DEFAULT_SIZE (256 GB) are
    excluded even if macOS reports them as "removable" — external NVMe/SSD
    enclosures do that. Pass show_all=True (GUI toggle / CLI --all) to list
    them as well.

    with_mounts is a Windows-only fold-in used by the GUI's background scan:
    each device dict then carries its mounted partitions ("mounts") from the
    same query, so the GUI never has to spawn a second lookup per disk.
    """
    if is_windows():
        devices = list_windows_devices(with_mounts=with_mounts)
    elif is_macos():
        devices = list_macos_devices()
    elif is_linux():
        devices = list_linux_devices()
    else:
        devices = []
    if not show_all:
        devices = [d for d in devices if d["size"] <= MAX_DEFAULT_SIZE]
    return devices
