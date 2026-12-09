r"""Raw-disk access on Windows: the sector-aligned stream wrapper.

A handle to \\.\PhysicalDriveN only accepts reads and writes that start on a
sector boundary and run whole sectors long. SectorStream hides that, so the
FAT patcher can keep doing `seek(off); write(32 bytes)`. These tests use an
ordinary file as the stand-in device and a 4096-byte sector, which is the
worst case a real reader can present.
"""

import os
import struct
import tempfile

from fixture_fat import make_knulli_fat, seed_knulli_boot_files

from burner.bootpatch import patch_boot_partition, show_boot_partition_state
from burner.rawio import (
    FSCTL_DISMOUNT_VOLUME,
    FSCTL_LOCK_VOLUME,
    FSCTL_UNLOCK_VOLUME,
    SectorStream,
    _parse_geometry,
    _volume_path,
    disk_geometry,
    is_block_device,
    lock_volume,
    open_target_stream,
    probe_write_denied,
)
from burner.writer import flash, verify


def test_fsctl_codes_are_the_real_control_codes():
    r"""FSCTL_LOCK_VOLUME is 0x90018, FSCTL_DISMOUNT_VOLUME 0x90020.

    The plausible-looking 0x9013/0x9014 are not control codes at all: the call
    returns ERROR_NOT_SUPPORTED, the volume stays mounted, and every write into
    it is refused with ERROR_ACCESS_DENIED.
    """
    assert FSCTL_LOCK_VOLUME == 0x00090018
    assert FSCTL_DISMOUNT_VOLUME == 0x00090020
    assert FSCTL_UNLOCK_VOLUME == 0x0009001C


def test_volume_path_spellings():
    # "\\.\Z" (no colon) is not a volume: CreateFileW fails with
    # ERROR_FILE_NOT_FOUND, so the colon has to be added.
    assert _volume_path("Z") == "\\\\.\\Z:"
    assert _volume_path("Z:") == "\\\\.\\Z:"
    assert _volume_path("Z:\\") == "\\\\.\\Z:"
    assert _volume_path("\\\\.\\Z:") == "\\\\.\\Z:"
    # Volume GUID paths lose only the trailing backslash (with it, CreateFileW
    # opens the root directory and fails with ERROR_PATH_NOT_FOUND - verified on
    # a real card).
    guid = "\\\\?\\Volume{af6ff5b7-08a4-4650-be8c-e695dd240089}"
    assert _volume_path(guid + "\\") == guid
    assert _volume_path(guid) == guid


def test_sector_stream_completes_short_writes():
    """A raw device may accept fewer bytes than asked; the rest must not be lost."""
    import io

    class Stingy(io.BytesIO):
        def write(self, b):
            return super().write(bytes(b)[:512])

    backing = Stingy(bytes(4096))
    stream = SectorStream(backing, sector=512, size=4096)
    stream.seek(0)
    stream.write(b"\xab" * 2048)
    assert backing.getvalue()[:2048] == b"\xab" * 2048


def test_geometry_offsets():
    """DISK_GEOMETRY_EX puts DiskSize at 32 and BytesPerSector at 24."""
    data = bytearray(64)
    struct.pack_into("<I", data, 0, 0)          # DiskType
    struct.pack_into("<Q", data, 8, 122934)     # Tracks
    struct.pack_into("<Q", data, 16, 512)       # SectorsPerTrack
    struct.pack_into("<Q", data, 24, 512)       # BytesPerSector
    struct.pack_into("<Q", data, 32, 64424509440)  # DiskSize
    assert _parse_geometry(bytes(data)) == (64424509440, 512)
    assert _parse_geometry(b"") is None


def test_disk_geometry_on_a_plain_file_is_unusable():
    with tempfile.NamedTemporaryFile(suffix=".img") as fh:
        assert disk_geometry(fh.name) == (0, 512)


def test_lock_volume_returns_none_for_a_missing_drive():
    """No exception, no handle: the caller falls back to best-effort unmount."""
    assert lock_volume("Q:") is None or os.name != "nt"


def test_open_target_stream_uses_the_explicit_size(monkeypatch, tmp_path):
    r"""SectorStream needs the device size.

    The geometry IOCTL is not implemented by many card readers, so the size
    `Get-Disk` reported has to be plumbed through, otherwise SEEK_END and the
    "read to the end of the card" path silently go nowhere.
    """
    path = str(tmp_path / "card.bin")
    with open(path, "wb") as fh:
        fh.write(b"\x00" * 4096)
    monkeypatch.setattr("burner.rawio._is_windows_raw_path", lambda target: True)
    monkeypatch.setattr("burner.rawio.disk_geometry", lambda target: (0, 512))
    monkeypatch.setattr("burner.rawio.open_raw_handle",
                        lambda target: open(target, "r+b", buffering=0))
    stream = open_target_stream(path, size=4096)
    assert stream.size == 4096
    stream.seek(4096 - 8)
    assert len(stream.read()) == 8
    stream.close()


def test_is_block_device():
    assert is_block_device("/dev/sdb")
    assert is_block_device("\\\\.\\PhysicalDrive4")
    assert not is_block_device("C:\\images\\knulli.img")
    assert not is_block_device("/tmp/card.bin")


def test_unaligned_reads_and_writes_round_trip():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "fakecard.bin")
        with open(path, "wb") as fh:
            fh.write(b"\x00" * 4096 * 4)

        with open(path, "r+b") as fh:
            stream = SectorStream(fh, sector=4096, size=4096 * 4)
            stream.seek(1000)
            stream.write(b"ABCDEFGH")
            stream.seek(1000)
            assert stream.read(8) == b"ABCDEFGH"
            # the rest of the sector is preserved, not zeroed
            stream.seek(996)
            assert stream.read(4) == b"\x00\x00\x00\x00"
            stream.seek(1008)
            assert stream.read(16) == b"\x00" * 16
            # a single byte near the end of the "card"
            stream.seek(4096 * 4 - 1)
            stream.write(b"\xff")
            stream.seek(4096 * 4 - 3)
            assert stream.read(3) == b"\x00\x00\xff"
            stream.seek(0)
            assert len(stream.read()) == 4096 * 4
            stream.close()

        with open(path, "rb") as fh:
            raw = fh.read()
        assert raw[1000:1008] == b"ABCDEFGH"
        assert raw[-1:] == b"\xff"
        assert raw.count(b"\x00") == len(raw) - 9


def test_sector_aligned_writes_take_the_fast_path():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "fakecard.bin")
        with open(path, "wb") as fh:
            fh.write(b"\x00" * 512 * 8)
        with open(path, "r+b") as fh:
            stream = SectorStream(fh, sector=512)
            stream.seek(0)
            stream.write(b"a" * 512)
            stream.seek(512)
            stream.write(b"b" * 1024)
            stream.flush()
            stream.close()
        with open(path, "rb") as fh:
            data = fh.read()
        assert data[:512] == b"a" * 512
        assert data[512:1536] == b"b" * 1024
        assert data[1536:] == b"\x00" * (512 * 8 - 1536)


def test_flash_a_non_sector_multiple_through_the_stream():
    """knulli images are sector multiples, but a trailing partial chunk must
    still land correctly instead of raising Invalid argument."""
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "image.img")
        dst = os.path.join(tmp, "card.bin")
        data = os.urandom(8 * 1024 * 1024) + b"tail" * 7
        with open(src, "wb") as fh:
            fh.write(data)
        with open(dst, "wb") as fh:
            fh.write(b"\x00" * (len(data) + 4096))
        with open(src, "rb") as source, open(dst, "r+b") as raw:
            stream = SectorStream(raw, sector=4096)
            written, records = flash(source, stream)
            stream.close()
        assert written == len(data)
        with open(dst, "rb") as fh:
            assert fh.read(len(data)) == data
        with open(dst, "rb") as raw:
            stream = SectorStream(raw, sector=4096)
            assert not verify(stream, records)
            stream.close()


def test_fat_patch_through_sector_stream_matches_a_plain_write(monkeypatch):
    """The byte-level result must be identical to the plain-file path used on
    Linux, or the read-back verification and fsck assertions are meaningless."""
    from burner.fatfs import FatFS

    # New entries carry the current time; freeze it so both runs match.
    monkeypatch.setattr(FatFS, "_fat_timestamp", staticmethod(lambda now=None: (0x6000, 0x5B83)))
    with tempfile.TemporaryDirectory() as tmp:
        plain = make_knulli_fat(os.path.join(tmp, "plain.bin"))
        wrapped = make_knulli_fat(os.path.join(tmp, "wrapped.bin"))
        seed_knulli_boot_files(plain)
        seed_knulli_boot_files(wrapped)

        with open(plain, "r+b") as fh:
            patch_boot_partition(fh, "rg-cubexx", base=0)
            fh.flush()
        with open(wrapped, "r+b") as fh:
            stream = SectorStream(fh, sector=4096)
            patch_boot_partition(stream, "rg-cubexx", base=0)
            stream.close()

        # Everything the patcher can touch lives in the first 16 MiB.
        limit = 16 * 1024 * 1024
        with open(plain, "rb") as a, open(wrapped, "rb") as b:
            assert a.read(limit) == b.read(limit)

        with open(wrapped, "rb") as fh:
            state = show_boot_partition_state(fh, base=0)
        assert state["knulli.device"] == "rg-cubexx"
        assert "knulli_logo=bootlogo-720x720.bmp" in state["knulli.env"]
        assert state["extlinux_default"] == "rg-cubexx"


class _RdiskLike:
    """A file-like object enforcing the macOS /dev/rdiskN rules measured on
    real hardware (2026-12-05): every read and write must start on a 512-byte
    boundary *and* run whole sectors long — anything else fails with EINVAL.
    lseek(SEEK_END) reports 0, like the raw device does."""

    def __init__(self, path):
        self.fh = open(path, "r+b", buffering=0)
        self.pos = 0
        self.size = os.path.getsize(path)
        self.violations = []

    def _check(self, off, n, kind):
        if off % 512 or n % 512:
            self.violations.append((kind, off, n))
            raise OSError(22, "Invalid argument")

    def seek(self, off, whence=os.SEEK_SET):
        if whence == os.SEEK_END:
            return 0
        if whence == os.SEEK_CUR:
            off += self.pos
        self.fh.seek(off)
        self.pos = off
        return off

    def tell(self):
        return self.pos

    def read(self, n=-1):
        if n < 0:
            n = self.size - self.pos
        self._check(self.pos, n, "read")
        data = self.fh.read(n)
        self.pos += len(data)
        return data

    def write(self, b):
        self._check(self.pos, len(b), "write")
        n = self.fh.write(bytes(b))
        self.pos += n
        return n

    def flush(self):
        self.fh.flush()

    def close(self):
        self.fh.close()


def test_macos_raw_device_gets_sector_stitched_io(monkeypatch, tmp_path):
    r"""Regression for the real-hardware flash failure on macOS (2026-12-05).

    /dev/rdiskN rejects any read or write whose offset or length is not a
    multiple of 512 with EINVAL — including the FAT patcher's 32-byte directory
    entries and single-byte delete markers. open_target_stream must therefore
    wrap macOS raw devices in SectorStream, exactly like Windows raw drives;
    before that fix the pin step died with OSError [Errno 22] after a
    successful 5.5 GB flash. Plain files keep the unwrapped path (no rule).
    """
    from burner import rawio

    path = make_knulli_fat(os.path.join(tmp_path, "card.bin"))
    seed_knulli_boot_files(path)
    fake_dev = "/dev/rdisk99"
    opened = []

    real_open = open

    def fake_open(target, mode="r+b", *args, **kwargs):
        if target != fake_dev:
            return real_open(target, mode, *args, **kwargs)
        buffering = kwargs.get("buffering", args[0] if args else -1)
        assert buffering == 0, "raw devices must be opened unbuffered"
        sim = _RdiskLike(path)
        opened.append(sim)
        return sim

    monkeypatch.setattr(rawio, "is_macos", lambda: True)
    monkeypatch.setattr("builtins.open", fake_open)

    stream = rawio.open_target_stream(fake_dev, size=os.path.getsize(path))
    assert isinstance(stream, SectorStream)
    patch_boot_partition(stream, "rg34xx")
    stream.close()

    sim = opened[0]
    assert sim.violations == [], f"unaligned/short I/O reached the device: {sim.violations}"
    with real_open(path, "rb") as fh:
        state = show_boot_partition_state(fh)
    assert state["knulli.device"] == "rg34xx"


def test_plain_files_are_not_wrapped_in_a_sector_stream(monkeypatch, tmp_path):
    """--target-file and test fixtures are ordinary files: no alignment rule,
    so they must keep the plain buffered open (and stay fast for big writes)."""
    from burner import rawio

    path = str(tmp_path / "card.bin")
    with open(path, "wb") as fh:
        fh.write(b"\x00" * 4096)
    monkeypatch.setattr(rawio, "is_macos", lambda: True)
    stream = rawio.open_target_stream(path, size=4096)
    assert not isinstance(stream, SectorStream)
    stream.close()


def test_write_probe_only_applies_to_windows_physical_drives():
    r"""`probe_write_denied` is how the burner checks that the dismount really
    took effect. It must be a no-op for anything that is not a Windows physical
    drive: a Unix device path or a test file is never write-blocked by a mount
    manager."""
    assert probe_write_denied("/dev/sdb", 37748736) is False
    with tempfile.NamedTemporaryFile(suffix=".bin") as fh:
        fh.write(b"\x00" * 1024)
        fh.flush()
        assert probe_write_denied(fh.name, 0) is False
