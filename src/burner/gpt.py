"""GPT handling for flashed knulli cards.

Two jobs:

1. **Find the boot FAT** inside a flashed image or card (`find_boot_fat`). The
   partition table is validated the way Linux does it - header CRC, entry-array
   CRC, partitions inside the device - with the backup header as a fallback,
   and a sector scan of the start of the card as the last resort.

2. **Keep the partition table valid on a card bigger than the image**
   (`fit_gpt_to_disk`, `repair_gpt`). An image's backup GPT sits at the end of
   the *image*, not at the end of the card. Windows treats that as damage and
   "repairs" the table the next time it touches the disk: it writes a backup at
   the end of the card, copies the entry array to LBA 2-33 and rewrites the
   primary header - with an entry-array pointer that, on knulli H700 images,
   lands inside the boot package (LBA 35264 instead of 160). The primary GPT is
   then invalid; Windows and Linux fall back to the backup, but the handheld's
   boot chain stops after the U-Boot splash. The LBA 2-33 copy also overwrites
   the boot0 copy that knulli keeps at 8 KiB.

   `fit_gpt_to_disk` does what `sgdisk -e` does: same partitions, same
   entry-array location, the backup header and array moved to the last sectors
   of the card and the primary header, protective MBR and CRCs updated to
   match. A table that already describes the whole card gives Windows nothing
   to repair. `repair_gpt` rebuilds a primary header that Windows already
   damaged, from the intact backup.

All offsets are the standard UEFI header layout (entry LBA at 72, entry count
at 80, entry size at 84, entry CRC at 88).
"""

from __future__ import annotations

import struct
import zlib

SECTOR = 512
# knulli keeps the bootloader and the boot package before the boot FAT; this
# much of the target is enough to find it without reading the whole card.
SCAN_LIMIT = 64 * 1024 * 1024
MAX_ENTRIES = 1024
_BLOCK = 1 << 20

SIGNATURE = b"EFI PART"


class GptError(ValueError):
    """The partition table is missing or cannot be repaired safely."""


# --------------------------------------------------------------------- helpers
def _stream_size(stream):
    """Total bytes of `stream`, or 0 when the size cannot be determined."""
    size = getattr(stream, "size", None)
    if size:
        return size
    try:
        stream.seek(0, 2)
        return stream.tell()
    except (OverflowError, OSError, ValueError):
        return 0


def _read(stream, offset, length):
    stream.seek(offset)
    data = stream.read(length)
    return data if data else b""


def _write(stream, offset, data):
    stream.seek(offset)
    stream.write(data)


def _sectors(nbytes):
    return (nbytes + SECTOR - 1) // SECTOR


def _header_crc(raw, hsize):
    body = bytearray(raw[:hsize])
    body[16:20] = b"\x00\x00\x00\x00"
    return zlib.crc32(bytes(body)) & 0xFFFFFFFF


def parse_header(raw):
    """Decode a GPT header sector into a dict (no I/O), or None."""
    if len(raw) < 92 or raw[:8] != SIGNATURE:
        return None
    hsize = struct.unpack_from("<I", raw, 12)[0]
    if not 92 <= hsize <= SECTOR:
        return None
    my, alt, first, last = struct.unpack_from("<QQQQ", raw, 24)
    entry_lba, count, esize, ecrc = struct.unpack_from("<QIII", raw, 72)
    return {
        "raw": bytes(raw[:SECTOR]),
        "hsize": hsize,
        "crc_ok": struct.unpack_from("<I", raw, 16)[0] == _header_crc(raw, hsize),
        "my_lba": my,
        "alt_lba": alt,
        "first_usable": first,
        "last_usable": last,
        "disk_guid": bytes(raw[56:72]),
        "entry_lba": entry_lba,
        "num_entries": count,
        "entry_size": esize,
        "entry_crc": ecrc,
    }


def build_header(template, **fields):
    """A header sector from `template` (a parse_header dict) with fields replaced.

    The header CRC is recomputed; everything else (revision, disk GUID, the
    rest of the sector) is copied from the template.
    """
    raw = bytearray(template["raw"].ljust(SECTOR, b"\x00"))
    values = {k: template[k] for k in ("my_lba", "alt_lba", "first_usable",
                                       "last_usable", "entry_lba", "num_entries",
                                       "entry_size", "entry_crc")}
    values.update(fields)
    struct.pack_into("<QQQQ", raw, 24, values["my_lba"], values["alt_lba"],
                     values["first_usable"], values["last_usable"])
    struct.pack_into("<QIII", raw, 72, values["entry_lba"], values["num_entries"],
                     values["entry_size"], values["entry_crc"])
    struct.pack_into("<I", raw, 16, _header_crc(raw, template["hsize"]))
    return bytes(raw)


def _parse_entries(table, entry_size):
    partitions = []
    for i in range(len(table) // entry_size):
        e = table[i * entry_size:(i + 1) * entry_size]
        if not any(e[:16]):
            continue  # unused slot
        first = struct.unpack_from("<Q", e, 32)[0]
        last = struct.unpack_from("<Q", e, 40)[0]
        name = e[56:128].decode("utf-16-le", "replace").split("\x00")[0]
        partitions.append({"name": name, "first_lba": first, "last_lba": last,
                           "type_guid": bytes(e[:16]),
                           "attributes": struct.unpack_from("<Q", e, 48)[0]})
    return partitions


def read_header(stream, lba, size=None):
    """Read and fully validate the GPT header at `lba`.

    Returns the header dict with `valid`, `problem`, `entries` (raw array) and
    `partitions` filled in. `valid` means: signature, header CRC, the header's
    own LBA, a sane entry array inside the device whose CRC matches, and every
    partition inside the usable area.
    """
    raw = _read(stream, lba * SECTOR, SECTOR)
    hdr = parse_header(raw)
    if hdr is None:
        return {"valid": False, "problem": f"no GPT header at LBA {lba}", "lba": lba}
    hdr["lba"] = lba
    hdr["valid"] = False
    last_lba = size // SECTOR - 1 if size else None

    def fail(problem):
        hdr["problem"] = problem
        return hdr

    if not hdr["crc_ok"]:
        return fail(f"header CRC wrong at LBA {lba}")
    if hdr["my_lba"] != lba:
        return fail(f"header at LBA {lba} says it lives at LBA {hdr['my_lba']}")
    count, esize = hdr["num_entries"], hdr["entry_size"]
    if not 1 <= count <= MAX_ENTRIES or esize < 128 or esize % 8:
        return fail(f"implausible entry array ({count} x {esize} bytes)")
    span = count * esize
    if hdr["entry_lba"] < 2 or (last_lba is not None
                                and hdr["entry_lba"] + _sectors(span) - 1 > last_lba):
        return fail(f"entry array at LBA {hdr['entry_lba']} is outside the device")
    try:
        table = _read(stream, hdr["entry_lba"] * SECTOR, span)
    except (OverflowError, OSError, ValueError) as exc:
        return fail(f"entry array unreadable: {exc}")
    hdr["entries"] = table
    if len(table) < span or zlib.crc32(table) & 0xFFFFFFFF != hdr["entry_crc"]:
        return fail(f"entry array CRC wrong (header points at LBA {hdr['entry_lba']})")
    parts = _parse_entries(table, esize)
    for p in parts:
        if not (hdr["first_usable"] <= p["first_lba"] <= p["last_lba"] <= hdr["last_usable"]):
            return fail(f"partition {p['name']!r} lies outside the usable area")
        if last_lba is not None and p["last_lba"] > last_lba:
            return fail(f"partition {p['name']!r} ends beyond the device")
    hdr["partitions"] = parts
    hdr["valid"] = True
    hdr["problem"] = None
    return hdr


def gpt_status(stream, size=None):
    """Describe the partition table of a card or image.

    Returns {"primary": hdr, "backup": hdr, "ok": bool, "problems": [...]}.
    `ok` means: a valid primary, a valid backup in the device's last sector, and
    both describing the same entry array - the state that neither Windows nor a
    bootloader has any reason to "fix".
    """
    if size is None:
        size = _stream_size(stream)
    last = size // SECTOR - 1 if size else None
    primary = read_header(stream, 1, size)
    candidates = []
    if last:
        candidates.append(last)
    if primary.get("alt_lba") and primary["alt_lba"] not in candidates \
            and (last is None or primary["alt_lba"] <= last):
        candidates.append(primary["alt_lba"])
    backup = {"valid": False, "problem": "no backup GPT header found"}
    for lba in candidates:
        backup = read_header(stream, lba, size)
        if backup["valid"]:
            break
    problems = []
    if not primary["valid"]:
        problems.append("primary GPT: " + primary["problem"])
    if not backup["valid"]:
        problems.append("backup GPT: " + backup["problem"])
    if primary["valid"] and backup["valid"]:
        if primary["entries"] != backup["entries"]:
            problems.append("primary and backup GPT describe different partitions")
        if last is not None and (primary["alt_lba"] != last or backup["lba"] != last):
            problems.append(f"backup GPT is at LBA {backup['lba']}, not at the end of "
                            f"the device (LBA {last})")
    return {"primary": primary, "backup": backup, "ok": not problems,
            "problems": problems, "last_lba": last}


def parse_gpt(stream, size=None):
    """Partitions as dicts (name, first_lba, last_lba, ...).

    The primary table is used when it is valid, otherwise the backup (as Linux
    does). Raises ValueError when there is no GPT header at all; returns [] when
    there is one but neither copy can be trusted.
    """
    if size is None:
        size = _stream_size(stream)
    if parse_header(_read(stream, SECTOR, SECTOR)) is None:
        raise ValueError("no GPT header at LBA 1")
    status = gpt_status(stream, size)
    for hdr in (status["primary"], status["backup"]):
        if hdr["valid"]:
            return hdr["partitions"]
    return []


# -------------------------------------------------------------- boot FAT lookup
def _is_fat32(stream, offset, size=None):
    """True if `offset` starts a plausible FAT32 volume spanning `size` bytes.

    `size` may be None/0 when the target's length is unknown (a raw drive whose
    geometry IOCTL is not implemented); then only the volume's own metadata is
    checked.
    """
    if offset < 0:
        return False
    stream.seek(offset)
    boot = stream.read(SECTOR)
    if len(boot) < SECTOR or boot[510:512] != b"\x55\xAA" or boot[13] == 0:
        return False
    fat_size = struct.unpack_from("<I", boot, 36)[0]
    if fat_size == 0:
        return False
    reserved = struct.unpack_from("<H", boot, 14)[0]
    num_fats = boot[16]
    if not (1 <= num_fats <= 4):
        return False
    if size and reserved + num_fats * fat_size > size // SECTOR:
        return False
    stream.seek(offset + reserved * SECTOR)
    fat_head = stream.read(8)
    if len(fat_head) < 8:
        return False
    e0, e1 = struct.unpack("<II", fat_head)
    return e0 >= 0x0FFFFFF8 and e1 >= 0x0FFFFFF8


def scan_for_boot_fat(stream, size=None, limit=SCAN_LIMIT):
    """Find the boot FAT by testing sector-aligned offsets near the start.

    Used when there is no usable partition table (bare FAT images, or a card
    whose primary and backup GPT are both damaged). With no known size the scan
    covers `limit` bytes.
    """
    if size is None:
        size = _stream_size(stream)
    end = min(size, limit) if size else limit
    pos = 0
    while pos < end:
        stream.seek(pos)
        chunk = stream.read(min(_BLOCK, end - pos))
        if not chunk:
            break
        for i in range(0, len(chunk) - SECTOR + 1, SECTOR):
            sector = chunk[i:i + SECTOR]
            if sector[510:512] != b"\x55\xAA" or sector[13] == 0:
                continue
            offset = pos + i
            span = size - offset if size else None
            if _is_fat32(stream, offset, span):
                return {"name": "boot", "offset": offset, "size": span or 0}
        pos += len(chunk)
    return None


def find_boot_fat(stream):
    """Find the boot FAT partition inside the flashed target.

    Prefers the GPT (primary, then backup); falls back to a scan of the first
    64 MB when neither copy of the table can be trusted.
    """
    size = _stream_size(stream)
    try:
        partitions = parse_gpt(stream, size)
    except ValueError:
        partitions = []

    named = [p for p in partitions
             if "boot" in p["name"].lower() or "knulli" in p["name"].lower()]
    for part in named + [p for p in partitions if p not in named]:
        offset = part["first_lba"] * SECTOR
        span = (part["last_lba"] - part["first_lba"] + 1) * SECTOR
        if _is_fat32(stream, offset, span):
            return {"name": part["name"], "offset": offset, "size": span}

    found = scan_for_boot_fat(stream, size)
    if found:
        return found
    raise ValueError("no FAT32 boot partition found")


# --------------------------------------------------------- fitting / repairing
def _update_protective_mbr(stream, last_lba):
    """Grow the 0xEE protective partition to cover the device (UEFI 5.2.3).

    Only a pure protective MBR (one 0xEE entry starting at LBA 1) is touched; a
    hybrid MBR is left alone. Returns True when the sector was rewritten.
    """
    mbr = bytearray(_read(stream, 0, SECTOR))
    if len(mbr) < SECTOR or mbr[510:512] != b"\x55\xAA":
        return False
    entries = [mbr[446 + 16 * i:462 + 16 * i] for i in range(4)]
    used = [e for e in entries if e[4] != 0]
    if len(used) != 1 or used[0][4] != 0xEE or entries[0][4] != 0xEE:
        return False
    if struct.unpack_from("<I", mbr, 446 + 8)[0] != 1:
        return False
    wanted = min(last_lba, 0xFFFFFFFF)
    if struct.unpack_from("<I", mbr, 446 + 12)[0] == wanted:
        return False
    struct.pack_into("<I", mbr, 446 + 12, wanted)
    _write(stream, 0, bytes(mbr))
    return True


def fit_gpt_to_disk(stream, disk_size):
    """Move the backup GPT to the end of the device (what `sgdisk -e` does).

    The partitions, the primary entry array and its location are not touched;
    only the primary header (alternate LBA, last usable LBA, CRC), the backup
    header and array at the end of the device and the protective MBR size
    change. Requires a valid primary GPT. Returns a dict describing what was
    done; `changed` is False when the table already fits the device.
    """
    if not disk_size or disk_size % SECTOR:
        raise GptError(f"device size {disk_size} is not a whole number of sectors")
    last = disk_size // SECTOR - 1
    primary = read_header(stream, 1, disk_size)
    if not primary["valid"]:
        raise GptError("primary GPT is not valid (" + primary["problem"] + "); "
                       "use repair_gpt / `knulli-burner fix-gpt`")
    table = primary["entries"]
    array_sectors = _sectors(len(table))
    backup_entry_lba = last - array_sectors
    last_usable = backup_entry_lba - 1
    end_of_data = max([p["last_lba"] for p in primary["partitions"]] or [0])
    if end_of_data > last_usable:
        raise GptError("the partitions do not fit on this device")

    status = gpt_status(stream, disk_size)
    mbr_changed = False
    if status["ok"] and primary["last_usable"] == last_usable:
        mbr_changed = _update_protective_mbr(stream, last)
        return {"changed": mbr_changed, "mbr_changed": mbr_changed,
                "old_alt_lba": primary["alt_lba"], "alt_lba": last}

    old_alt = primary["alt_lba"]
    padded = table.ljust(array_sectors * SECTOR, b"\x00")
    backup = build_header(primary, my_lba=last, alt_lba=1, last_usable=last_usable,
                          entry_lba=backup_entry_lba)
    new_primary = build_header(primary, alt_lba=last, last_usable=last_usable)

    # Backup first, primary last: at every point at least one valid copy exists.
    _write(stream, backup_entry_lba * SECTOR, padded)
    _write(stream, last * SECTOR, backup)
    _write(stream, SECTOR, new_primary)
    mbr_changed = _update_protective_mbr(stream, last)

    # The image's own backup header now sits in free space inside the usable
    # area. Wipe it so no tool mistakes it for the current table.
    stale_wiped = False
    if old_alt != last and end_of_data < old_alt < backup_entry_lba:
        stale = parse_header(_read(stream, old_alt * SECTOR, SECTOR))
        if stale is not None and stale["disk_guid"] == primary["disk_guid"]:
            _write(stream, old_alt * SECTOR, bytes(SECTOR))
            stale_wiped = True
    try:
        stream.flush()
    except (AttributeError, OSError):
        pass
    return {"changed": True, "mbr_changed": mbr_changed, "old_alt_lba": old_alt,
            "alt_lba": last, "last_usable": last_usable,
            "stale_backup_wiped": stale_wiped}


def _array_copies(stream, crc, nbytes, below_lba):
    """LBAs in [2, below_lba) holding an entry array whose CRC is `crc`."""
    end = min(below_lba, SCAN_LIMIT // SECTOR)
    data = _read(stream, 0, end * SECTOR + nbytes)
    found = []
    for lba in range(2, end):
        start = lba * SECTOR
        chunk = data[start:start + nbytes]
        if len(chunk) == nbytes and chunk[:16] != bytes(16) \
                and zlib.crc32(chunk) & 0xFFFFFFFF == crc:
            found.append(lba)
    return found


def repair_gpt(stream, disk_size, dry_run=False):
    """Make the partition table valid again and fit it to the device.

    * valid primary: only `fit_gpt_to_disk`.
    * damaged primary, valid backup: the primary header is rebuilt from the
      backup. Its entry-array pointer is set to an intact copy of the array that
      already exists before the first partition - the image's own location
      (LBA 160 on knulli H700 images) is preferred over the LBA 2 copy Windows
      writes, because LBA 2-33 overlaps the boot0 slot at 8 KiB. Nothing is
      written into the bootloader area.

    Returns {"actions": [...], "status_before": ..., "status_after": ...}.
    """
    before = gpt_status(stream, disk_size)
    actions = []
    if before["ok"]:
        return {"actions": [], "status_before": before, "status_after": before}

    primary, backup = before["primary"], before["backup"]
    if not primary["valid"]:
        if not backup["valid"]:
            raise GptError("neither the primary nor the backup GPT is intact; "
                           "re-flash the card")
        table = backup["entries"]
        copies = _array_copies(stream, backup["entry_crc"], len(table),
                               backup["first_usable"])
        if not copies:
            raise GptError("the backup GPT is intact, but there is no copy of its "
                           "partition array before the first partition to point the "
                           "primary header at; re-flash the card")
        preferred = [lba for lba in copies if lba >= 34]
        entry_lba = (preferred or copies)[0]
        new_primary = build_header(backup, my_lba=1, alt_lba=backup["lba"],
                                   entry_lba=entry_lba)
        actions.append(f"rebuilt the primary GPT header from the backup at LBA "
                       f"{backup['lba']}, entry array at LBA {entry_lba} "
                       f"(was LBA {primary.get('entry_lba', '?')})")
        if not dry_run:
            _write(stream, SECTOR, new_primary)

    if dry_run:
        actions.append("would move the backup GPT to the end of the device")
        return {"actions": actions, "status_before": before, "status_after": None}

    fit = fit_gpt_to_disk(stream, disk_size)
    if fit["changed"] and fit["old_alt_lba"] != fit["alt_lba"]:
        actions.append(f"backup GPT moved from LBA {fit['old_alt_lba']} to the end "
                       f"of the device (LBA {fit['alt_lba']})")
    if fit["mbr_changed"]:
        actions.append("protective MBR resized to cover the whole device")
    after = gpt_status(stream, disk_size)
    return {"actions": actions, "status_before": before, "status_after": after}
