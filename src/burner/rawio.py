"""Raw block-device access helpers.

On Linux/macOS a whole disk is an ordinary file: `/dev/sdb` can be seeked and
written byte by byte. Windows is not so forgiving — a handle to
`\\\\.\\PhysicalDriveN` only accepts reads and writes that start on a sector
boundary and run a whole number of sectors long. A 32-byte directory entry or
a single-byte flag write therefore raises `OSError: [Errno 22] Invalid
argument`.

`SectorStream` presents such a handle as a byte-addressed stream: every access
is widened to whole sectors and trimmed in memory, so the FAT patcher can keep
doing `seek(off); write(32 bytes)` unchanged. Sector-aligned accesses (the 8
MiB flash chunks) bypass the read-modify-write entirely, so bulk flashing is
not slowed down.

The same module exposes the disk geometry (size and logical sector size) via
`IOCTL_DISK_GET_DRIVE_GEOMETRY_EX`, which is how `device_size()` and the
sector-size detection work without shelling out to PowerShell.
"""

from __future__ import annotations

import ctypes
import os
import struct
import time

from .platform import is_macos, is_windows

SECTOR = 512

INVALID_HANDLE = (1 << 64) - 1
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 1
FILE_SHARE_WRITE = 2
OPEN_EXISTING = 3

IOCTL_DISK_GET_DRIVE_GEOMETRY_EX = 0x002700C0
IOCTL_DISK_UPDATE_PROPERTIES = 0x00100140
# The real control codes (winioctl.h). The values most home-made scripts use,
# 0x9013/0x9014, are not real IOCTLs: the call fails with ERROR_NOT_SUPPORTED
# and the volume stays mounted, which is why raw writes into the card come back
# as "Access is denied".
FSCTL_LOCK_VOLUME = 0x00090018
FSCTL_DISMOUNT_VOLUME = 0x00090020
FSCTL_UNLOCK_VOLUME = 0x0009001C
FSCTL_IS_VOLUME_MOUNTED = 0x00090028
# DISK_GEOMETRY_EX = DISK_GEOMETRY (DiskType @0, PartitionType @4, Tracks @8,
# SectorsPerTrack @16, BytesPerSector @24) followed by DiskSize @32 and Data[].
_GEOMETRY_SIZE_OFFSET = 32
_GEOMETRY_SECTOR_SIZE_OFFSET = 24


def _k32():
    """kernel32 with the handle types spelled out.

    Without `argtypes` ctypes passes a 64-bit HANDLE as a C int, which either
    truncates the handle or raises OverflowError, and `GetLastError` is not
    recorded. `use_last_error=True` makes `ctypes.get_last_error()` reliable.

    Returns None when kernel32 cannot be loaded (i.e. the code is not really
    running on Windows), so a helper called from a mocked Windows path fails
    quietly instead of crashing.
    """
    cached = getattr(_k32, "dll", None)
    if cached is not None:
        return cached
    try:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
    except Exception:
        return None
    k.CreateFileW.restype = ctypes.c_void_p
    k.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                              ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                              ctypes.c_void_p]
    k.DeviceIoControl.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
                                  ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32,
                                  ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    # Without these, a 64-bit seek is silently truncated to 32 bits and the
    # buffer sizes are passed as C ints.
    k.SetFilePointerEx.argtypes = [ctypes.c_void_p, ctypes.c_longlong,
                                   ctypes.c_void_p, ctypes.c_uint32]
    k.ReadFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
                           ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
    k.WriteFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
                            ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
    _k32.dll = k
    return k


def is_block_device(target):
    """True for a whole-disk target (Linux/macOS device or Windows physical drive)."""
    return target.startswith("/dev/") or target.startswith("\\\\.\\")


def _is_windows_raw_path(target):
    return is_windows() and target.startswith("\\\\.\\")


def _device_io_control(handle, ioctl, out_size=64):
    """Return (ok, bytes) for a DeviceIoControl call with no input buffer."""
    k = _k32()
    if k is None:
        return False, b""
    out = (ctypes.c_uint8 * out_size)()
    read = ctypes.c_uint32()
    ok = k.DeviceIoControl(
        handle, ioctl, None, 0, out, out_size, ctypes.byref(read), None
    )
    return bool(ok), bytes(out[:read.value])


def _open_handle(path, access, share):
    """CreateFileW wrapper returning None for a failed open."""
    k = _k32()
    if k is None:
        return None
    handle = k.CreateFileW(path, access, share, None, OPEN_EXISTING, 0, None)
    if handle is None or handle == INVALID_HANDLE:
        return None
    return handle


def _close_handle(handle):
    """CloseHandle that never raises, even when kernel32 is unavailable."""
    k = _k32()
    if k is None or handle is None:
        return
    try:
        k.CloseHandle(handle)
    except Exception:
        pass


def open_raw_handle(path):
    """Open a Windows \\\\.\\PhysicalDriveN handle.

    `open()` normally works, but on some Python/Windows combinations it raises
    WinError 1 ("Incorrect function") for device paths; `os.open` is the
    documented fallback.
    """
    try:
        return open(path, "r+b", buffering=0)
    except OSError:
        fd = os.open(path, os.O_RDWR)
        return os.fdopen(fd, "r+b", buffering=0)


def _parse_geometry(data):
    """(size, sector) from the DISK_GEOMETRY_EX buffer, or None if too short."""
    if len(data) < _GEOMETRY_SIZE_OFFSET + 8:
        return None
    size = struct.unpack_from("<Q", data, _GEOMETRY_SIZE_OFFSET)[0]
    sector = struct.unpack_from("<Q", data, _GEOMETRY_SECTOR_SIZE_OFFSET)[0]
    return size, sector or SECTOR


def disk_geometry(path):
    """(total_bytes, sector_size) for a Windows physical drive, or (0, SECTOR).

    Opening the physical drive needs administrator rights, so this quietly
    returns nothing useful when the caller is unprivileged. Some USB readers do
    not implement the geometry IOCTL at all ("The operation is not supported on
    removable media"); callers then fall back to `Get-Disk`.
    """
    if not _is_windows_raw_path(path):
        return 0, SECTOR
    handle = _open_handle(path, GENERIC_READ | GENERIC_WRITE,
                          FILE_SHARE_READ | FILE_SHARE_WRITE)
    if handle is None:
        return 0, SECTOR
    try:
        ok, data = _device_io_control(handle, IOCTL_DISK_GET_DRIVE_GEOMETRY_EX, 64)
    finally:
        _close_handle(handle)
    if not ok or len(data) < _GEOMETRY_SIZE_OFFSET + 8:
        return 0, SECTOR
    size = struct.unpack_from("<Q", data, _GEOMETRY_SIZE_OFFSET)[0]
    sector = struct.unpack_from("<Q", data, _GEOMETRY_SECTOR_SIZE_OFFSET)[0]
    return size, sector or SECTOR


def refresh_disk_properties(path):
    """Ask Windows to re-read the partition table of a physical drive."""
    if not _is_windows_raw_path(path):
        return False
    handle = _open_handle(path, GENERIC_READ | GENERIC_WRITE,
                          FILE_SHARE_READ | FILE_SHARE_WRITE)
    if handle is None:
        return False
    try:
        ok, _data = _device_io_control(handle, IOCTL_DISK_UPDATE_PROPERTIES, 0)
    finally:
        _close_handle(handle)
    return ok


def _volume_path(volume):
    """The CreateFileW path of a volume handle.

    `Z`, `Z:`, `Z:\\` or `\\\\.\\Z:` all become `\\\\.\\Z:` (the trailing colon
    is not optional: `\\\\.\\Z` fails with ERROR_FILE_NOT_FOUND).
    `\\\\?\\Volume{GUID}\\` becomes `\\\\?\\Volume{GUID}`: with the trailing
    backslash the path names the volume's root directory and the open fails
    with ERROR_PATH_NOT_FOUND.
    """
    volume = str(volume).strip().rstrip("\\")
    if volume.startswith("\\\\?\\"):
        return volume
    if volume.startswith("\\\\.\\"):
        volume = volume[4:]
    if not volume.endswith(":"):
        volume += ":"
    return "\\\\.\\" + volume


def lock_volume(volume, tries=3, delay=0.25):
    """Lock and dismount a Windows volume, keeping the handle open.

    A write to `\\\\.\\PhysicalDriveN` is refused with ERROR_ACCESS_DENIED for
    every sector that lies inside a *mounted* volume, so the volumes of the
    target card have to be taken offline before flashing. Locking rather than
    only dismounting matters: the lock stops Explorer or an indexer from
    re-mounting the volume half way through the flash.

    Returns the open volume handle, which the caller must keep until the write
    is finished (closing it releases the lock). Returns None when the volume
    cannot be locked. Needs administrator rights.
    """
    if not is_windows():
        return None
    handle = _open_handle(_volume_path(volume), GENERIC_READ | GENERIC_WRITE,
                          FILE_SHARE_READ | FILE_SHARE_WRITE)
    if handle is None:
        return None
    for attempt in range(tries):
        if _device_io_control(handle, FSCTL_LOCK_VOLUME)[0]:
            _device_io_control(handle, FSCTL_DISMOUNT_VOLUME)
            return handle
        # Forced dismount invalidates every other open handle on the volume,
        # which is what lets the lock succeed on the next attempt.
        _device_io_control(handle, FSCTL_DISMOUNT_VOLUME)
        if attempt < tries - 1:
            time.sleep(delay)
    _close_handle(handle)
    return None


def release_volume(handle):
    """Unlock and close a handle obtained from `lock_volume`."""
    if handle is None:
        return
    try:
        _device_io_control(handle, FSCTL_UNLOCK_VOLUME)
    except Exception:
        pass
    try:
        _close_handle(handle)
    except Exception:
        pass


def lock_and_dismount(volume):
    """Take a Windows volume offline and return whether that worked.

    The handle is closed straight away, so the OS may mount the volume again
    later; use `lock_volume()` when the write has to be protected for a longer
    period.
    """
    handle = lock_volume(volume)
    if handle is None:
        return False
    release_volume(handle)
    return True


ERROR_ACCESS_DENIED = 5


def probe_write_denied(path, offset, length=SECTOR):
    """True when Windows refuses a raw write at `offset` on a physical drive.

    The probe writes back the bytes that are already there, so the card is not
    modified. Windows answers ERROR_ACCESS_DENIED for every range that overlaps
    a *mounted* volume on the drive - that is exactly what makes a flash fail
    half way through, so this is how the burner checks that the dismount really
    took effect.
    """
    if not _is_windows_raw_path(path):
        return False
    handle = _open_handle(path, GENERIC_READ | GENERIC_WRITE,
                          FILE_SHARE_READ | FILE_SHARE_WRITE)
    if handle is None:
        return False
    k = _k32()
    try:
        if not k.SetFilePointerEx(handle, offset, None, 0):
            return False
        buf = (ctypes.c_uint8 * length)()
        read = ctypes.c_uint32(0)
        if not k.ReadFile(handle, buf, length, ctypes.byref(read), None):
            return False
        if not k.SetFilePointerEx(handle, offset, None, 0):
            return False
        written = ctypes.c_uint32(0)
        if k.WriteFile(handle, buf, length, ctypes.byref(written), None):
            return False
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED
    finally:
        k.CloseHandle(handle)


class SectorStream:
    """Present a raw Windows disk as a byte-addressed stream.

    `read`/`write` accept arbitrary offsets and lengths; each is rounded out to
    a sector boundary and the edge sectors are stitched in memory. Writes that
    are already sector-aligned (every chunk of the flash loop) go straight to
    the device with no read-modify-write.
    """

    def __init__(self, fh, sector=SECTOR, size=None):
        self.fh = fh
        self.sector = sector or SECTOR
        self.size = size
        self.pos = 0

    # ---------------------------------------------------------------- low level
    def _block(self, start, end):
        """Read [start, end), both already sector-aligned."""
        self.fh.seek(start)
        data = self.fh.read(end - start)
        if len(data) < end - start:  # last partial sector at the end of the card
            data += b"\x00" * (end - start - len(data))
        return data

    def _aligned(self, length):
        return self.pos % self.sector == 0 and length % self.sector == 0

    # ---------------------------------------------------------------- stream API
    def seek(self, off, whence=os.SEEK_SET):
        if whence == os.SEEK_CUR:
            off = self.pos + off
        elif whence == os.SEEK_END:
            off = (self.size or 0) + off
        self.pos = max(0, off)
        return self.pos

    def tell(self):
        return self.pos

    def read(self, n=-1):
        if n < 0:
            end = self.size if self.size else (1 << 26)
            if end <= self.pos:
                return b""
            n = end - self.pos
        start = (self.pos // self.sector) * self.sector
        end = ((self.pos + n + self.sector - 1) // self.sector) * self.sector
        data = self._block(start, end)[self.pos - start :][:n]
        self.pos += len(data)
        return data

    def _write_all(self, offset, data):
        """Write `data` at `offset`, looping over short writes.

        An unbuffered FileIO returns how many bytes WriteFile accepted; a raw
        device may accept less than asked, and silently dropping the rest would
        leave a hole only the read-back verification (if enabled) would find.
        """
        view = memoryview(data)
        done = 0
        while done < len(view):
            self.fh.seek(offset + done)
            n = self.fh.write(view[done:])
            if not n:
                raise OSError(f"short write at offset {offset + done}: device "
                              f"accepted 0 of {len(view) - done} bytes")
            done += n

    def write(self, data):
        if not data:
            return 0
        if self._aligned(len(data)):
            self._write_all(self.pos, data)
            self.pos += len(data)
            return len(data)
        start = (self.pos // self.sector) * self.sector
        end = ((self.pos + len(data) + self.sector - 1) // self.sector) * self.sector
        block = bytearray(self._block(start, end))
        s = self.pos - start
        block[s:s + len(data)] = data
        self._write_all(start, bytes(block))
        self.pos += len(data)
        return len(data)

    def flush(self):
        self.fh.flush()

    def fileno(self):
        return self.fh.fileno()

    def close(self):
        self.fh.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.flush()
        self.close()


def open_target_stream(target, mode="r+b", size=None):
    """Open a flash target, wrapping raw devices in a SectorStream.

    `size` is the device size in bytes. The geometry IOCTL is not implemented by
    every USB reader ("not supported on removable media"), so the caller can
    pass the size it got from `Get-Disk`; without it SectorStream falls back to
    unbounded reads, which is fine for flashing but not for SEEK_END.

    macOS /dev/rdiskN has the same rule as Windows raw drives — verified on
    real hardware (2026-12-05): every read and write must start on a 512-byte
    boundary *and* run whole sectors long, anything else fails with EINVAL.
    The FAT patcher's surgical writes (32-byte directory entries, single-byte
    delete markers) would all be rejected, so raw devices get the same
    sector-stitching wrapper Windows uses. Plain files have no such rule and
    stay unwrapped; aligned full-sector writes pass through SectorStream
    untouched, so bulk flashing keeps its speed.
    """
    if _is_windows_raw_path(target):
        geo_size, sector = disk_geometry(target)
        fh = open_raw_handle(target)
        return SectorStream(fh, sector=sector, size=size or geo_size or None)
    if is_macos() and target.startswith("/dev/rdisk"):
        # Unbuffered: SectorStream does its own sector-aligned I/O; Python's
        # buffer would only add a second (misaligned) layer on top.
        fh = open(target, mode, buffering=0)
        return SectorStream(fh, sector=SECTOR, size=size or None)
    return open(target, mode)
