import json
import os
import plistlib
import re
import shutil
import subprocess
import sys

import pytest

from burner import devices as devices_module
from burner.devices import (
    GET_DISK_MOUNTS_SCRIPT,
    GET_DISK_SCRIPT,
    device_size,
    list_devices,
    list_macos_devices,
    list_windows_devices,
    mounted_devices_for,
    release_windows_volumes,
    unmount_device,
    unmount_windows_device,
)


PLIST = {
    "AllDisksAndPartitions": [
        {"DeviceIdentifier": "disk0", "Size": 1000555581440,
         "Content": "GUID_partition_scheme", "OSInternal": False},
        {"DeviceIdentifier": "disk3", "Size": 994610155520,
         "Content": "Apple_APFS_Container", "OSInternal": True},
        {"DeviceIdentifier": "disk4", "Size": 2147483648,
         "Content": "GUID_partition_scheme", "OSInternal": False},
        {"DeviceIdentifier": "disk15", "Size": 62599987200,
         "Content": "GUID_partition_scheme", "OSInternal": False},
        {"DeviceIdentifier": "disk7", "Size": 3600000000000,
         "Content": "GUID_partition_scheme", "OSInternal": False},
    ]
}

INFO = {
    "disk0": {"Removable": False, "Internal": True, "Ejectable": False,
              "BusProtocol": "", "MediaName": "Apple Internal", "Size": 1000555581440},
    "disk4": {"Removable": False, "Internal": False, "Ejectable": False,
              "DeviceLocation": "disk image", "MediaName": "Disk Image",
              "Size": 2147483648},
    "disk15": {"Removable": True, "Internal": True, "Ejectable": True,
               "BusProtocol": "Secure Digital", "MediaName": "Built In SDXC Reader",
               "Size": 62599987200},
    "disk7": {"Removable": True, "ExternalPhysicalDisk": True,
              "BusProtocol": "External", "MediaName": "WD_BLACK SN850X HS 4000GB",
              "Size": 3600000000000},
}


class FakeDevices:
    """monkeypatch helper: fake subprocess.run for diskutil calls"""

    def __init__(self):
        self.calls = []

    def run(self, cmd, capture_output=True, check=False, **kw):
        self.calls.append(cmd)
        class R:
            returncode = 0
        r = R()
        if cmd[:3] == ["diskutil", "list", "-plist"]:
            r.stdout = plistlib.dumps(PLIST)
        elif cmd[:2] == ["diskutil", "info"]:
            r.stdout = plistlib.dumps(INFO.get(cmd[3].split("/")[-1], {}))
        elif cmd[:2] == ["diskutil", "unmountDisk"]:
            r.stdout = b"Unmounted disk15"
        else:
            r.stdout = b""
        return r


def test_macos_device_filter(monkeypatch):
    """The diskutil parsing is exercised on every platform by forcing the
    macOS branch, so the filtering logic is covered even on Linux/CI."""
    fake = FakeDevices()
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr("subprocess.run", fake.run)
    devices = list_macos_devices()
    paths = [d["path"] for d in devices]
    assert "/dev/disk15" in paths          # SD card
    assert "/dev/disk4" not in paths       # disk image excluded
    assert "/dev/disk0" not in paths       # internal non-removable excluded
    sd = next(d for d in devices if d["path"] == "/dev/disk15")
    assert sd["size"] == 62599987200
    assert sd["removable"] is True
    assert sd["name"] == "Built In SDXC Reader"


def test_size_cap_hides_large_external_drives(monkeypatch):
    """External NVMe SSDs report Removable=True on macOS; the default device
    list must hide drives over 256 GB unless show_all is passed."""
    fake = FakeDevices()
    # Force the dispatch through burner.devices' platform predicates, not
    # sys.platform: is_windows() keys off os.name == "nt", so patching
    # sys.platform alone would still take the Windows branch on a Windows host.
    monkeypatch.setattr(devices_module, "is_windows", lambda: False)
    monkeypatch.setattr(devices_module, "is_macos", lambda: True)
    monkeypatch.setattr("subprocess.run", fake.run)
    paths = [d["path"] for d in list_devices()]
    assert "/dev/disk15" in paths          # SD reader stays
    assert "/dev/disk7" not in paths       # 3.6 TB external hidden by default
    paths = [d["path"] for d in list_devices(show_all=True)]
    assert "/dev/disk7" in paths


def test_size_cap_applies_to_linux_devices(monkeypatch):
    """The 256 GB guard is applied after enumeration, on every platform."""
    fake = [
        {"path": "/dev/sdh", "name": "sdh", "size": 62599987200, "removable": True},
        {"path": "/dev/sdb", "name": "sdb", "size": 3600000000000, "removable": True},
    ]
    monkeypatch.setattr("burner.devices.list_linux_devices", lambda: fake)
    # Same as above: patch the predicates list_devices() dispatches through,
    # not sys.platform (is_windows() keys off os.name).
    monkeypatch.setattr(devices_module, "is_windows", lambda: False)
    monkeypatch.setattr(devices_module, "is_macos", lambda: False)
    monkeypatch.setattr(devices_module, "is_linux", lambda: True)
    assert [d["path"] for d in list_devices()] == ["/dev/sdh"]
    assert len(list_devices(show_all=True)) == 2


def test_mount_parsing_macos_and_linux():
    import os
    import tempfile

    with tempfile.NamedTemporaryFile("w", suffix=".mounts", delete=False) as fh:
        fh.write("/dev/disk15s1 on /Volumes/KNULLI (msdos, local, nodev)\n"
                 "/dev/disk15s2 on /Volumes/SHARE (exfat, local, nodev)\n"
                 "/dev/disk0s2 on / (apfs, local, read-only)\n")
        path = fh.name
    try:
        mounts = mounted_devices_for("/dev/disk15", mounts_path=path)
        assert mounts == [("/dev/disk15s1", "/Volumes/KNULLI"),
                         ("/dev/disk15s2", "/Volumes/SHARE")]
        assert mounted_devices_for("/dev/disk0", mounts_path=path) == [("/dev/disk0s2", "/")]
    finally:
        os.unlink(path)


def test_device_size_from_diskutil(monkeypatch):
    """Raw block-device sizes on macOS come from diskutil, not lseek."""
    fake = FakeDevices()
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr("subprocess.run", fake.run)
    assert device_size("/dev/disk15") == 62599987200


def test_raw_device_path_mac(monkeypatch):
    from burner.devices import raw_device_path

    assert raw_device_path("/tmp/test.img") == "/tmp/test.img"
    assert raw_device_path("/dev/sdh") == "/dev/sdh"
    monkeypatch.setattr(sys, "platform", "darwin")
    assert raw_device_path("/dev/disk15") == "/dev/rdisk15"
    assert raw_device_path("/dev/disk15s1") == "/dev/rdisk15s1"


# ---------------------------------------------------------------- Windows
# Canned `Get-Disk` output from a machine with an SD card in the reader.
GET_DISK = [
    {"Number": 0, "Size": 2000398934016, "FriendlyName": "NVMe SSD", "BusType": "NVMe",
     "MediaType": "Fixed hard disk media",
     "IsSystem": True, "IsBoot": True, "IsOffline": False, "IsReadOnly": False},
    {"Number": 4, "Size": 64424509440, "FriendlyName": "SD card", "BusType": "SD",
     "MediaType": "Removable Media",
     "IsSystem": False, "IsBoot": False, "IsOffline": False, "IsReadOnly": False},
    {"Number": 5, "Size": 32212254720, "FriendlyName": "USB stick", "BusType": "USB",
     "MediaType": "Removable Media",
     "IsSystem": False, "IsBoot": False, "IsOffline": False, "IsReadOnly": False},
    {"Number": 6, "Size": 1500000000000, "FriendlyName": "External HDD", "BusType": "USB",
     "MediaType": "Fixed hard disk media",
     "IsSystem": False, "IsBoot": False, "IsOffline": False, "IsReadOnly": False},
    {"Number": 7, "Size": 64424509440, "FriendlyName": "Card in a reader", "BusType": "USB",
     "MediaType": "Removable Media",
     "IsSystem": False, "IsBoot": False, "IsOffline": True, "IsReadOnly": False},
]


def pretend_windows(monkeypatch):
    r"""Make `devices` believe it is on Windows.

    The enumeration/filtering code is platform-independent once the PowerShell
    stub answers, so patching the one platform check lets the Windows paths be
    tested on Linux and macOS too - which is how the `\\.\PhysicalDriveN` path,
    the BusType filter and the size cap are validated without a Windows machine.
    """
    monkeypatch.setattr(devices_module, "is_windows", lambda: True)


class FakePS:
    """Records the PowerShell script that was run and answers with canned output.

    `partitions` are `Get-Partition` rows for the disk under test.
    """

    def __init__(self, rows=None, partitions=None):
        self.rows = rows if rows is not None else GET_DISK
        self.partitions = [dict(p) for p in (partitions or [])]
        self.scripts = []

    def run(self, cmd, capture_output=True, check=False, **kw):
        script = cmd[-1]
        self.scripts.append(script)

        class R:
            returncode = 0

        r = R()
        if "Get-Disk" in script and "-Number" in script:
            number = int(script.split("-Number")[1].split(")")[0].split("|")[0].strip())
            rows = [d for d in self.rows if d.get("Number") == number]
            if ".Size" in script:
                r.stdout = str(rows[0]["Size"]) if rows else "0"
            else:
                r.stdout = json.dumps(rows[0]) if rows else "null"
        elif "Disks" in script and "Partitions" in script:
            # the combined GUI poll script: disks + mounted partitions in one pass
            r.stdout = json.dumps({"Disks": self.rows, "Partitions": self.partitions})
        elif "Get-Partition" in script:
            r.stdout = json.dumps(self.partitions)
        elif "Get-Disk" in script:
            r.stdout = json.dumps(self.rows)
        else:
            r.stdout = ""
        return r


def test_windows_device_paths_and_filter(monkeypatch):
    r"""The device path is `\\.\PhysicalDriveN`, never `\\.\PhysicalDiskN`, and
    BusType (not the non-existent `Removable`) is what identifies a card."""
    fake = FakePS()
    monkeypatch.setattr("subprocess.run", fake.run)
    devices = list_windows_devices()
    paths = [d["path"] for d in devices]
    assert paths == ["\\\\.\\PhysicalDrive4", "\\\\.\\PhysicalDrive5",
                     "\\\\.\\PhysicalDrive6"]
    # the system NVMe drive and an offline card are filtered out
    assert "PhysicalDrive0" not in "".join(paths)
    assert "PhysicalDrive7" not in "".join(paths)
    assert "PhysicalDisk" not in fake.scripts[0]
    script = fake.scripts[0]
    assert "IsSystem" in script and "IsBoot" in script and "IsOffline" in script
    sd = next(d for d in devices if d["path"] == "\\\\.\\PhysicalDrive4")
    assert sd["name"] == "SD card"
    assert sd["removable"] is True
    assert sd["size"] == 64424509440
    usb = next(d for d in devices if d["path"] == "\\\\.\\PhysicalDrive5")
    assert usb["removable"] is True     # WMI MediaType says "Removable Media"
    assert usb["kind"] == "USB card"    # a card in a USB reader is still a card
    hdd = next(d for d in devices if d["path"] == "\\\\.\\PhysicalDrive6")
    assert hdd["removable"] is False    # an external enclosure is not a card
    assert hdd["kind"] == "USB drive"


def test_no_internal_device_is_ever_a_candidate(monkeypatch):
    """BusType NVMe/SCSI/SATA is internal: it must never be offered, not even
    with --all / the "show larger than 256 GB" toggle."""
    pretend_windows(monkeypatch)
    fake = FakePS(rows=[
        {"Number": 0, "Size": 2000398934016, "FriendlyName": "NVMe SSD",
         "BusType": "NVMe", "MediaType": "Fixed hard disk media",
         "IsSystem": False, "IsBoot": False, "IsOffline": False, "IsReadOnly": False},
        {"Number": 3, "Size": 1000000000000, "FriendlyName": "Internal SATA",
         "BusType": "SATA", "MediaType": "Fixed hard disk media",
         "IsSystem": False, "IsBoot": False, "IsOffline": False, "IsReadOnly": False},
        {"Number": 4, "Size": 64424509440, "FriendlyName": "SD card",
         "BusType": "SD", "MediaType": "Removable Media",
         "IsSystem": False, "IsBoot": False, "IsOffline": False, "IsReadOnly": False},
    ])
    monkeypatch.setattr("subprocess.run", fake.run)
    for show_all in (False, True):
        assert [d["path"] for d in list_devices(show_all=show_all)] == [
            "\\\\.\\PhysicalDrive4"
        ]


def test_windows_device_single_disk_json_object(monkeypatch):
    """ConvertTo-Json returns an object (not a list) when there is one disk."""
    fake = FakePS(rows=[{"Number": 2, "Size": 32000000000, "FriendlyName": "SD",
                        "BusType": "MMC"}])
    monkeypatch.setattr("subprocess.run", fake.run)
    devices = list_windows_devices()
    assert devices == [{"path": "\\\\.\\PhysicalDrive2", "name": "SD",
                       "label": "External Drive", "size": 32000000000,
                       "removable": True, "bus": "MMC", "kind": "MMC card"}]


def test_generic_reader_names_are_relabelled(monkeypatch):
    """Cheap readers identify themselves as "Generic MassStorageClass", which is
    meaningless in a target list; the GUI and CLI show "External Drive" instead,
    while a real vendor name is kept."""
    fake = FakePS(rows=[
        {"Number": 1, "Size": 62883102720, "FriendlyName": "Generic MassStorageClass",
         "BusType": "USB", "MediaType": "Removable Media",
         "IsSystem": False, "IsBoot": False, "IsOffline": False, "IsReadOnly": False},
        {"Number": 8, "Size": 32000000000, "FriendlyName": "SanDisk Ultra",
         "BusType": "SD", "MediaType": "Removable Media",
         "IsSystem": False, "IsBoot": False, "IsOffline": False, "IsReadOnly": False},
    ])
    monkeypatch.setattr("subprocess.run", fake.run)
    devices = {d["path"]: d for d in list_windows_devices()}
    assert devices["\\\\.\\PhysicalDrive1"]["name"] == "Generic MassStorageClass"
    assert devices["\\\\.\\PhysicalDrive1"]["label"] == "External Drive"
    assert devices["\\\\.\\PhysicalDrive8"]["label"] == "SanDisk Ultra"


def test_windows_devices_respect_the_size_cap(monkeypatch):
    fake = FakePS()
    monkeypatch.setattr("subprocess.run", fake.run)
    pretend_windows(monkeypatch)
    paths = [d["path"] for d in list_devices()]
    assert "\\\\.\\PhysicalDrive6" not in paths      # 1.5 TB external hidden
    assert "\\\\.\\PhysicalDrive4" in paths          # the SD card stays
    assert "\\\\.\\PhysicalDrive6" in [d["path"] for d in list_devices(show_all=True)]


def test_windows_device_size(monkeypatch):
    fake = FakePS()
    monkeypatch.setattr("subprocess.run", fake.run)
    pretend_windows(monkeypatch)
    assert device_size("\\\\.\\PhysicalDrive4") == 64424509440


def test_internal_devices_are_refused(monkeypatch):
    from burner.devices import is_internal_device

    fake = FakePS()
    monkeypatch.setattr("subprocess.run", fake.run)
    assert is_internal_device("\\\\.\\PhysicalDrive0") is True   # the system NVMe
    assert is_internal_device("\\\\.\\PhysicalDrive4") is False  # the SD card
    assert is_internal_device("\\\\.\\PhysicalDrive7") is True   # offline reader
    assert is_internal_device("/dev/sdb") is False  # no WMI lookup on Unix paths


def test_windows_mounts_are_scoped_to_one_disk(monkeypatch):
    fake = FakePS(partitions=[{"DiskNumber": 4, "DriveLetter": "Z"},
                              {"DiskNumber": 4, "DriveLetter": "Y"}])
    monkeypatch.setattr("subprocess.run", fake.run)
    pretend_windows(monkeypatch)
    mounts = mounted_devices_for("\\\\.\\PhysicalDrive4")
    dev = "\\\\.\\PhysicalDrive4"  # '\\.\PhysicalDrive4' addresses the whole physical drive
    assert mounts == [(dev, "Z:"), (dev, "Y:")]
    assert "DiskNumber 4" in fake.scripts[0]  # never a wildcard over all disks


def test_windows_devices_with_mounts_single_pass(monkeypatch):
    """The GUI poll answers disks and their mounted partitions in ONE
    PowerShell pass: the 3 s scan never spawns more than one child process,
    and selecting a target costs no mounted-volume query of its own. The
    partition rows are read-only and joined by DiskNumber — partitions of
    disks that are not candidates are ignored."""
    fake = FakePS(partitions=[
        {"DiskNumber": 4, "DriveLetter": "Z"},
        {"DiskNumber": 5, "DriveLetter": "W"},
        {"DiskNumber": 9, "DriveLetter": "Q"},   # not a candidate disk
    ])
    monkeypatch.setattr("subprocess.run", fake.run)
    pretend_windows(monkeypatch)
    devices = list_windows_devices(with_mounts=True)
    assert len(fake.scripts) == 1               # one powershell start, period
    script = fake.scripts[0]
    assert "Get-Disk" in script and "Get-Partition" in script
    by_path = {d["path"]: d for d in devices}
    dev4, dev5 = "\\\\.\\PhysicalDrive4", "\\\\.\\PhysicalDrive5"
    assert by_path[dev4]["mounts"] == [(dev4, "Z:")]
    assert by_path[dev5]["mounts"] == [(dev5, "W:")]
    assert by_path["\\\\.\\PhysicalDrive6"]["mounts"] == []  # unmounted card
    assert "PhysicalDrive9" not in by_path
    # the default (CLI) shape is unchanged: plain Get-Disk, no mounts key
    fake2 = FakePS(partitions=[{"DiskNumber": 4, "DriveLetter": "Z"}])
    monkeypatch.setattr("subprocess.run", fake2.run)
    plain = list_windows_devices()
    assert all("mounts" not in d for d in plain)
    assert "Get-Partition" not in fake2.scripts[0]


GUID_Z = "\\\\?\\Volume{11111111-2222-3333-4444-555555555555}"
GUID_X = "\\\\?\\Volume{aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee}"


def test_windows_unmount_never_touches_access_paths(monkeypatch):
    r"""Volumes are locked through their `\\?\Volume{GUID}` names: no drive
    letter is assigned or removed, because changing the disk's configuration is
    what invites Windows to rewrite the partition table of the card."""
    fake = FakePS(
        partitions=[
            {"DiskNumber": 4, "PartitionNumber": 1, "Offset": 37748736,
             "Size": 5368709120, "DriveLetter": "Z",
             "AccessPaths": ["Z:\\", GUID_Z + "\\"]},
            {"DiskNumber": 4, "PartitionNumber": 2, "Offset": 5406457856,
             "Size": 536870912, "DriveLetter": None, "AccessPaths": None},
        ],
    )
    monkeypatch.setattr("subprocess.run", fake.run)
    monkeypatch.setattr(devices_module, "blocked_windows_ranges", lambda device: [])
    locked = []
    monkeypatch.setattr(devices_module, "lock_volume",
                        lambda path: locked.append(path) or object())
    devices_module._LOCKED_VOLUMES.clear()
    released = unmount_windows_device("\\\\.\\PhysicalDrive4")
    assert released == ["Z:"]
    assert locked == [GUID_Z]                   # GUID path, no trailing backslash
    scripts = " ".join(fake.scripts)
    assert "AccessPath" not in scripts.replace("AccessPaths", "")
    assert "Remove-Partition" not in scripts
    assert "DiskNumber 4" in scripts            # never a wildcard over all disks
    devices_module._LOCKED_VOLUMES.clear()


def test_partition_volumes_prefers_guid_paths():
    rows = [
        {"PartitionNumber": 1, "DriveLetter": "D", "AccessPaths": ["D:\\", GUID_Z + "\\"]},
        {"PartitionNumber": 2, "DriveLetter": None, "AccessPaths": [GUID_X + "\\"]},
        {"PartitionNumber": 3, "DriveLetter": "E", "AccessPaths": ["E:\\"]},
        {"PartitionNumber": 4, "DriveLetter": None, "AccessPaths": None},
    ]
    fake = FakePS(partitions=rows)
    import subprocess as sp
    orig = sp.run
    sp.run = fake.run
    try:
        volumes = devices_module.partition_volumes(4)
    finally:
        sp.run = orig
    assert volumes == [("D:", GUID_Z), ("Volume{aaaaaaaa}", GUID_X), ("E:", "\\\\.\\E:")]


def test_unmount_re_scans_until_writes_are_allowed(monkeypatch):
    r"""A card with a stale partition table looks like one pseudo volume. Locking
    that makes the mount manager re-read the GPT and mount the real FAT volume,
    which blocks raw writes again - so unmounting has to re-enumerate the disk
    until nothing is write-blocked."""
    devices_module._LOCKED_VOLUMES.clear()
    volumes = [[("Z:", GUID_Z)], [("Z:", GUID_Z), ("D:", GUID_X)]]
    monkeypatch.setattr(devices_module, "partition_volumes",
                        lambda number: volumes.pop(0) if len(volumes) > 1 else volumes[0])
    blocked = [[(37748736, 5368709120)], []]
    calls = []

    def blocked_stub(device):
        calls.append(len(calls))
        return blocked[min(len(calls) - 1, 1)]

    monkeypatch.setattr(devices_module, "blocked_windows_ranges", blocked_stub)
    monkeypatch.setattr(devices_module, "lock_volume", lambda path: object())
    released = unmount_windows_device("\\\\.\\PhysicalDrive4")
    assert released == ["Z:", "D:"]
    assert len(calls) == 2
    devices_module._LOCKED_VOLUMES.clear()


def test_windows_unmount_keeps_the_volume_handles(monkeypatch):
    r"""A dismounted volume can be re-mounted by the OS the moment the handle
    is closed, so the handles have to survive until the write is finished, and
    releasing them must not touch the drive letters either."""
    fake = FakePS(partitions=[
        {"DiskNumber": 4, "PartitionNumber": 1, "Offset": 37748736, "Size": 5368709120,
         "DriveLetter": "Z", "AccessPaths": ["Z:\\", GUID_Z + "\\"]},
        {"DiskNumber": 4, "PartitionNumber": 2, "Offset": 5406457856, "Size": 536870912,
         "DriveLetter": None, "AccessPaths": [GUID_X + "\\"]},
    ])
    monkeypatch.setattr("subprocess.run", fake.run)
    monkeypatch.setattr(devices_module, "refresh_disk_properties", lambda path: True)
    monkeypatch.setattr(devices_module, "blocked_windows_ranges", lambda device: [])
    devices_module._LOCKED_VOLUMES.clear()
    handles = {}

    def lock(path):
        handles[path] = object()
        return handles[path]

    monkeypatch.setattr(devices_module, "lock_volume", lock)
    released = unmount_windows_device("\\\\.\\PhysicalDrive4")
    assert released == ["Z:", "Volume{aaaaaaaa}"]
    assert devices_module._LOCKED_VOLUMES == {
        (4, GUID_Z): (handles[GUID_Z], "Z:"),
        (4, GUID_X): (handles[GUID_X], "Volume{aaaaaaaa}"),
    }

    released_handles = []
    monkeypatch.setattr(devices_module, "release_volume",
                        lambda handle: released_handles.append(handle))
    n_scripts = len(fake.scripts)
    dropped = release_windows_volumes("\\\\.\\PhysicalDrive4")
    assert dropped == ["Z:", "Volume{aaaaaaaa}"]
    assert set(released_handles) == set(handles.values())
    assert not devices_module._LOCKED_VOLUMES
    assert fake.scripts[n_scripts:] == []      # no PowerShell at all on release


def test_windows_scripts_are_valid_powershell():
    """The mocked tests never parse the scripts, so a PowerShell syntax error
    (e.g. `not` instead of `-not`) silently returns an empty device list. Run the
    real parser and, on Windows, the real command."""
    if not shutil.which("powershell"):
        pytest.skip("PowerShell is not available")
    scripts = (GET_DISK_SCRIPT, GET_DISK_MOUNTS_SCRIPT)
    if sys.platform != "win32":
        # PowerShell 7 on macOS/Linux has no Get-CimInstance/Get-Disk (the
        # Storage and CIM cmdlets are Windows-only), so executing the script
        # there fails for reasons unrelated to its syntax. Parse it instead —
        # that still catches the syntax errors this test exists for.
        import tempfile

        for script in scripts:
            with tempfile.NamedTemporaryFile(
                "w", suffix=".ps1", delete=False, encoding="utf-8"
            ) as fh:
                fh.write(script)
                script_path = fh.name
            try:
                parse = (
                    "$t = $null; $e = $null\n"
                    "[System.Management.Automation.Language.Parser]::ParseFile("
                    f"'{script_path}', [ref]$t, [ref]$e) | Out-Null\n"
                    "if ($e -and $e.Count) { $e | ForEach-Object { $_.Message }; exit 1 }"
                )
                proc = subprocess.run(
                    ["powershell", "-NoProfile", "-NonInteractive", "-Command", parse],
                    capture_output=True, text=True,
                )
            finally:
                os.unlink(script_path)
            assert proc.returncode == 0, proc.stderr or proc.stdout
        return
    for script in scripts:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True,
        )
        assert proc.returncode == 0, proc.stderr
        assert "not recognized" not in proc.stderr

