import plistlib
import sys

from burner.devices import (
    device_size,
    list_devices,
    list_macos_devices,
    mounted_devices_for,
    unmount_device,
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
    monkeypatch.setattr(sys, "platform", "darwin")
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
