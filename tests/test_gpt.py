r"""Tests for the GPT handling on a flashed card.

The geometry is the real knulli H700 universal image: entry array at LBA 160,
first usable LBA 35296, boot0 at 256 KiB, boot package at 16 MiB, the boot FAT
("boot-resource") at LBA 73728 and a backup GPT at the end of the *image*.

The damaged shape is the one read back from a card Windows had "repaired": the
primary header points its entry array at LBA 35264 (inside the boot package),
the array was copied to LBA 2, and a backup was written at the end of the card.
That card loaded U-Boot and stopped at the splash screen.
"""

import struct
import zlib

import pytest

from burner.gpt import (
    GptError,
    build_header,
    find_boot_fat,
    fit_gpt_to_disk,
    gpt_status,
    parse_gpt,
    parse_header,
    repair_gpt,
    scan_for_boot_fat,
)

SECTOR = 512
BOOT_OFFSET = 37748736             # LBA 73728, as in a real knulli image
BOOT_LAST_LBA = 10559487
USERDATA_LAST_LBA = 11608063
IMAGE_LBAS = 11608104              # 5,943,349,248-byte image
CARD_SIZE = 62883102720            # the 64 GB card the damage was found on
FAT_SECTORS = 10224
ENTRY_LBA = 160
FIRST_USABLE = 35296
BOOT_PACKAGE = 16793600


class SparseStream:
    """A `size`-byte seek/read/write stream backed by a few regions plus a
    per-sector write overlay, so a 64 GB card costs a few KiB of memory."""

    def __init__(self, size, regions):
        self.size = size
        self.regions = sorted(regions)
        self.writes = {}
        self.pos = 0

    def seek(self, pos, whence=0):
        self.pos = pos if whence == 0 else (self.size + pos if whence == 2 else self.pos + pos)
        return self.pos

    def tell(self):
        return self.pos

    def read(self, n):
        n = max(0, min(n, self.size - self.pos))
        out = bytearray(n)
        end = self.pos + n
        for start, data in self.regions:
            a, b = max(self.pos, start), min(end, start + len(data))
            if a < b:
                out[a - self.pos:b - self.pos] = data[a - start:b - start]
        for lba in range(self.pos // SECTOR, (end + SECTOR - 1) // SECTOR):
            if lba in self.writes:
                s = lba * SECTOR
                a, b = max(self.pos, s), min(end, s + SECTOR)
                out[a - self.pos:b - self.pos] = self.writes[lba][a - s:b - s]
        self.pos = end
        return bytes(out)

    def write(self, data):
        assert self.pos % SECTOR == 0 and len(data) % SECTOR == 0, "sector-aligned only"
        for i in range(0, len(data), SECTOR):
            self.writes[(self.pos + i) // SECTOR] = bytes(data[i:i + SECTOR])
        self.pos += len(data)
        return len(data)

    def flush(self):
        pass


def knulli_boot_sector():
    """A knulli-style FAT32 boot sector (8 sectors per cluster, FAT at 32)."""
    boot = bytearray(512)
    boot[0:3] = b"\xeb\x58\x90"
    boot[3:11] = b"mkfs.fat"
    struct.pack_into("<H", boot, 11, 512)
    boot[13] = 8
    struct.pack_into("<H", boot, 14, 32)
    boot[16] = 2
    struct.pack_into("<I", boot, 32, (BOOT_LAST_LBA - 73728 + 1))
    struct.pack_into("<I", boot, 36, FAT_SECTORS)
    struct.pack_into("<I", boot, 44, 2)
    struct.pack_into("<H", boot, 48, 1)
    boot[66] = 0x29
    boot[510:512] = b"\x55\xAA"
    return bytes(boot)


def boot_fat():
    fat = bytearray(8 * SECTOR)
    struct.pack_into("<I", fat, 0, 0x0FFFFFF8)
    struct.pack_into("<I", fat, 4, 0x0FFFFFFF)
    struct.pack_into("<I", fat, 8, 0x0FFFFFF8)
    return bytes(fat)


def entry(idx, name, first_lba, last_lba, attrs=0):
    e = bytearray(128)
    e[0:16] = bytes(range(idx + 1, idx + 17))
    e[16:32] = bytes(range(0x40 + idx, 0x50 + idx))
    struct.pack_into("<QQQ", e, 32, first_lba, last_lba, attrs)
    e[56:128] = name.encode("utf-16-le").ljust(72, b"\x00")
    return bytes(e)


def entry_array():
    """128 x 128-byte entries, two used - exactly the knulli layout."""
    used = (entry(0, "boot-resource", 73728, BOOT_LAST_LBA, attrs=4)
            + entry(1, "userdata", BOOT_LAST_LBA + 1, USERDATA_LAST_LBA))
    return used.ljust(128 * 128, b"\x00")


def make_header(my_lba, alt_lba, entry_lba, last_usable, array):
    h = bytearray(512)
    h[0:8] = b"EFI PART"
    struct.pack_into("<I", h, 8, 0x10000)
    struct.pack_into("<I", h, 12, 92)
    struct.pack_into("<QQQQ", h, 24, my_lba, alt_lba, FIRST_USABLE, last_usable)
    h[56:72] = bytes.fromhex("994bbc55d4a3e84786b5fb60d32d8695")
    struct.pack_into("<QIII", h, 72, entry_lba, 128, 128, zlib.crc32(array))
    template = parse_header(bytes(h))
    return build_header(template)  # fills in the header CRC


def protective_mbr(last_lba):
    mbr = bytearray(512)
    mbr[446 + 4] = 0xEE
    struct.pack_into("<II", mbr, 446 + 8, 1, min(last_lba, 0xFFFFFFFF))
    mbr[510:512] = b"\x55\xAA"
    return bytes(mbr)


def flashed_card(size=CARD_SIZE):
    """The knulli image written byte for byte to a card of `size` bytes."""
    array = entry_array()
    image_last = IMAGE_LBAS - 1
    backup_entries = image_last - 32
    regions = [
        (0, protective_mbr(image_last)),
        (SECTOR, make_header(1, image_last, ENTRY_LBA, backup_entries - 1, array)),
        (ENTRY_LBA * SECTOR, array),
        (262144, b"\xbe\x04\x00\xeaeGON.BT0" + bytes(500)),
        (BOOT_PACKAGE, b"sunxi-package" + b"\x5a" * (1277952 - 13)),
        (BOOT_OFFSET, knulli_boot_sector()),
        (BOOT_OFFSET + 32 * SECTOR, boot_fat()),
        (backup_entries * SECTOR, array),
        (image_last * SECTOR, make_header(image_last, 1, backup_entries,
                                          backup_entries - 1, array)),
    ]
    return SparseStream(size, regions)


def windows_damaged_card():
    """What Windows left behind on the real card (see module docstring)."""
    card = flashed_card()
    last = CARD_SIZE // SECTOR - 1
    array = entry_array()
    card.writes[1] = make_header(1, last, 35264, last - 33, array)
    for i in range(32):
        card.writes[2 + i] = array[i * SECTOR:(i + 1) * SECTOR]
    for i in range(32):
        card.writes[last - 32 + i] = array[i * SECTOR:(i + 1) * SECTOR]
    card.writes[last] = make_header(last, 1, last - 32, last - 33, array)
    return card


# ---------------------------------------------------------------- lookup tests
def test_image_gpt_is_parsed_and_boot_fat_found():
    card = flashed_card(size=IMAGE_LBAS * SECTOR)
    parts = parse_gpt(card)
    assert [p["name"] for p in parts] == ["boot-resource", "userdata"]
    assert find_boot_fat(card) == {"name": "boot-resource", "offset": BOOT_OFFSET,
                                   "size": (BOOT_LAST_LBA - 73728 + 1) * SECTOR}
    status = gpt_status(card)
    assert status["ok"], status["problems"]


def test_header_offsets_are_the_uefi_layout():
    """Entry LBA at 72, count at 80, size at 84, CRC at 88 - not 56/64/68,
    which is the disk GUID."""
    raw = make_header(1, 99, ENTRY_LBA, 50, entry_array())
    hdr = parse_header(raw)
    assert hdr["entry_lba"] == ENTRY_LBA
    assert hdr["num_entries"] == 128 and hdr["entry_size"] == 128
    assert hdr["disk_guid"] == raw[56:72]


def test_header_with_a_wrong_crc_is_invalid():
    card = flashed_card(size=IMAGE_LBAS * SECTOR)
    card.seek(SECTOR)
    bad = bytearray(card.read(SECTOR))
    bad[16] ^= 0xFF
    card.writes[1] = bytes(bad)
    status = gpt_status(card)
    assert not status["primary"]["valid"]
    assert "header CRC" in status["primary"]["problem"]
    # the backup still describes the card
    assert parse_gpt(card)[0]["name"] == "boot-resource"


def test_windows_damage_is_detected_and_the_backup_is_used():
    card = windows_damaged_card()
    status = gpt_status(card)
    assert not status["ok"]
    assert "entry array CRC wrong (header points at LBA 35264)" in status["problems"][0]
    assert status["backup"]["valid"]
    # the lookup uses the intact backup, not the 64 MiB FAT scan
    assert find_boot_fat(card) == {"name": "boot-resource", "offset": BOOT_OFFSET,
                                   "size": (BOOT_LAST_LBA - 73728 + 1) * SECTOR}


def test_entry_array_beyond_the_end_of_the_card_is_ignored():
    card = SparseStream(IMAGE_LBAS * SECTOR, [
        (SECTOR, make_header(1, IMAGE_LBAS - 1, 10 ** 12, 100, entry_array())),
        (BOOT_OFFSET, knulli_boot_sector()),
        (BOOT_OFFSET + 32 * SECTOR, boot_fat()),
    ])
    assert parse_gpt(card) == []
    assert find_boot_fat(card)["offset"] == BOOT_OFFSET


def test_no_partition_table_at_all_is_found_by_scanning(tmp_path):
    """A bare boot-FAT image (no GPT) is still patched."""
    data = bytearray(2 * 1024 * 1024)
    data[SECTOR:SECTOR + 512] = knulli_boot_sector()
    struct.pack_into("<I", data, 32 + SECTOR, 4096)   # logical volume sectors
    struct.pack_into("<I", data, 36 + SECTOR, 2000)   # FAT size, fits in 2 MiB
    data[SECTOR + 32 * SECTOR:SECTOR + 32 * SECTOR + 8] = struct.pack(
        "<II", 0x0FFFFFF8, 0x0FFFFFFF)
    path = tmp_path / "bare.bin"
    path.write_bytes(bytes(data))
    with open(path, "rb") as fh:
        with pytest.raises(ValueError):
            parse_gpt(fh)
        assert scan_for_boot_fat(fh)["offset"] == SECTOR
        assert find_boot_fat(fh)["offset"] == SECTOR


def test_a_stream_whose_size_is_unknown_still_find_the_boot_fat():
    """A raw drive whose geometry IOCTL is not implemented reports no size;
    the lookup must not give up just because it cannot seek to the end."""
    import io

    from burner.rawio import SectorStream

    data = bytearray(2 * 1024 * 1024)
    data[SECTOR:SECTOR + 512] = knulli_boot_sector()
    struct.pack_into("<I", data, 32 + SECTOR, 4096)
    struct.pack_into("<I", data, 36 + SECTOR, 2000)
    data[SECTOR + 32 * SECTOR:SECTOR + 32 * SECTOR + 8] = struct.pack(
        "<II", 0x0FFFFFF8, 0x0FFFFFFF)
    stream = SectorStream(io.BytesIO(bytes(data)), sector=SECTOR, size=None)
    assert scan_for_boot_fat(stream)["offset"] == SECTOR
    assert find_boot_fat(stream)["offset"] == SECTOR


# ---------------------------------------------------------- fit / repair tests
def test_a_fresh_flash_to_a_bigger_card_is_not_ok_yet():
    """Byte-exact is not enough: the image's backup GPT is in the middle of the
    card, which is exactly what Windows goes on to "repair"."""
    status = gpt_status(flashed_card())
    assert status["primary"]["valid"]
    assert not status["ok"]
    assert "not at the end of the device" in status["problems"][0]


def test_fit_moves_the_backup_to_the_end_and_nothing_else():
    card = flashed_card()
    last = CARD_SIZE // SECTOR - 1
    result = fit_gpt_to_disk(card, CARD_SIZE)
    assert result["changed"] and result["mbr_changed"] and result["stale_backup_wiped"]

    status = gpt_status(card)
    assert status["ok"], status["problems"]
    primary = status["primary"]
    assert primary["entry_lba"] == ENTRY_LBA          # the array did not move
    assert primary["alt_lba"] == last
    assert primary["last_usable"] == last - 33        # what Windows computes too
    assert primary["first_usable"] == FIRST_USABLE
    assert [p["name"] for p in primary["partitions"]] == ["boot-resource", "userdata"]

    card.seek(0)
    mbr = card.read(SECTOR)
    assert struct.unpack_from("<I", mbr, 446 + 12)[0] == last  # covers the card
    # Only the MBR, the primary header, the stale image backup header and the
    # last 33 sectors were written - never the bootloader or the boot package.
    written = sorted(card.writes)
    assert written[:3] == [0, 1, IMAGE_LBAS - 1]
    assert written[3:] == list(range(last - 32, last + 1))
    assert card.writes[IMAGE_LBAS - 1] == bytes(SECTOR)


def test_fit_is_idempotent():
    card = flashed_card()
    fit_gpt_to_disk(card, CARD_SIZE)
    before = dict(card.writes)
    assert fit_gpt_to_disk(card, CARD_SIZE)["changed"] is False
    assert card.writes == before


def test_fit_on_a_card_the_size_of_the_image_changes_nothing():
    card = flashed_card(size=IMAGE_LBAS * SECTOR)
    card.writes.clear()
    card.regions[0] = (0, protective_mbr(IMAGE_LBAS - 1))
    assert fit_gpt_to_disk(card, IMAGE_LBAS * SECTOR)["changed"] is False
    assert card.writes == {}


def test_fit_refuses_a_damaged_primary():
    with pytest.raises(GptError):
        fit_gpt_to_disk(windows_damaged_card(), CARD_SIZE)


def test_fit_refuses_a_card_smaller_than_the_partitions():
    card = flashed_card(size=(USERDATA_LAST_LBA + 10) * SECTOR)
    with pytest.raises(GptError):
        fit_gpt_to_disk(card, (USERDATA_LAST_LBA + 10) * SECTOR)


def test_repair_points_the_primary_at_the_images_own_array():
    """The array exists at LBA 2 (Windows' copy) and LBA 160 (the image's).
    LBA 160 is chosen: LBA 2-33 overlaps the boot0 slot at 8 KiB."""
    card = windows_damaged_card()
    result = repair_gpt(card, CARD_SIZE)
    assert result["status_after"]["ok"], result["status_after"]["problems"]
    assert result["status_after"]["primary"]["entry_lba"] == ENTRY_LBA
    assert "entry array at LBA 160 (was LBA 35264)" in result["actions"][0]
    # nothing was written between the primary header and the first partition
    assert [lba for lba in card.writes if 2 <= lba < 73728 and lba not in range(2, 34)] == []


def test_repair_dry_run_writes_nothing():
    card = windows_damaged_card()
    before = dict(card.writes)
    result = repair_gpt(card, CARD_SIZE, dry_run=True)
    assert result["actions"] and result["status_after"] is None
    assert card.writes == before


def test_repair_of_a_healthy_card_does_nothing():
    card = flashed_card()
    fit_gpt_to_disk(card, CARD_SIZE)
    before = dict(card.writes)
    assert repair_gpt(card, CARD_SIZE)["actions"] == []
    assert card.writes == before


def test_repair_refuses_without_a_copy_of_the_array():
    card = windows_damaged_card()
    for lba in list(range(2, 34)):
        card.writes[lba] = bytes(SECTOR)
    card.regions = [r for r in card.regions if r[0] != ENTRY_LBA * SECTOR]
    with pytest.raises(GptError):
        repair_gpt(card, CARD_SIZE)
