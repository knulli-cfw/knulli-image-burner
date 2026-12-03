"""GPT partition-table parsing to locate the boot FAT partition inside the
full knulli image / flashed card."""

from __future__ import annotations

import struct

SECTOR = 512


def parse_gpt(stream):
    """Return list of partitions as dicts: name, first_lba, last_lba."""
    stream.seek(SECTOR)
    header = stream.read(SECTOR)
    if header[:8] != b"EFI PART":
        raise ValueError("no GPT header at LBA 1")
    entry_lba = struct.unpack_from("<Q", header, 72)[0]
    num_entries = struct.unpack_from("<I", header, 80)[0]
    entry_size = struct.unpack_from("<I", header, 84)[0] or 128
    stream.seek(entry_lba * SECTOR)
    table = stream.read(num_entries * entry_size)
    partitions = []
    for i in range(num_entries):
        e = table[i * entry_size:(i + 1) * entry_size]
        if not any(e[:16]):
            continue  # empty GUID -> end of table
        first = struct.unpack_from("<Q", e, 32)[0]
        last = struct.unpack_from("<Q", e, 40)[0]
        name = e[56:120].decode("utf-16").rstrip("\x00")
        partitions.append({"name": name, "first_lba": first, "last_lba": last})
    return partitions


def _is_fat32(stream, offset, size):
    """True if `offset` starts a plausible FAT32 volume spanning `size` bytes.

    knulli boot sectors are authored by the knulli build and use a nonstandard
    BPB field arrangement: reserved sectors at 14, FAT count as a 32-bit at 16,
    FAT size at 36, root cluster at 44.
    """
    stream.seek(offset)
    boot = stream.read(SECTOR)
    if boot[510:512] != b"\x55\xAA" or boot[13] == 0:
        return False
    fat_size = struct.unpack_from("<I", boot, 36)[0]
    if fat_size == 0:
        return False
    reserved = struct.unpack_from("<H", boot, 14)[0]
    num_fats = boot[16]
    if not (1 <= num_fats <= 4):
        return False
    if reserved + num_fats * fat_size > size // SECTOR:
        return False
    stream.seek(offset + reserved * SECTOR)
    fat_head = stream.read(8)
    if len(fat_head) < 8:
        return False
    e0, e1 = struct.unpack("<II", fat_head)
    return e0 >= 0x0FFFFFF8 and e1 >= 0x0FFFFFF8


def find_boot_fat(stream):
    """Find the boot FAT partition inside the flashed target.

    Prefers the GPT partition table. If the target has no GPT (e.g. a bare
    boot-FAT image written directly to the target), treat the whole stream as
    one FAT volume.
    """
    try:
        partitions = parse_gpt(stream)
    except ValueError:
        stream.seek(0, 2)
        size = stream.tell()
        if _is_fat32(stream, 0, size):
            return {"name": "boot", "offset": 0, "size": size}
        raise
    for part in partitions:
        offset = part["first_lba"] * SECTOR
        size = (part["last_lba"] - part["first_lba"] + 1) * SECTOR
        if _is_fat32(stream, offset, size):
            return {"name": part["name"], "offset": offset, "size": size}
    raise ValueError("no FAT32 boot partition found")
