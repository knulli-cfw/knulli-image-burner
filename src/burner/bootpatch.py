"""Patch the boot FAT partition of a flashed knulli card to pin a board.

A universal knulli card pins a specific H700 board with three files on the
boot partition (verified against a real knulli card):
  knulli.device             -> "<slug>\n"
  extlinux/extlinux.conf   -> `default <slug>` line
  knulli.env               -> knulli_device=<slug> and knulli_logo=<bootlogo>

When no board is selected nothing is written: extlinux keeps
`default select`, and the device boots the chooser (knulli-devsel).

Device-specific images (e.g. the gladiator builds) ship without these files
and their boot FAT has no free clusters inside the partition: patching such
an image degrades gracefully (the files are skipped with a warning) rather
than corrupting neighbouring partitions.
"""

from __future__ import annotations

import re
import struct

from .fatfs import FAT32_MARKER, FatError, FatFS
from .gpt import find_boot_fat
from .models import logo_for

# Windows mounts the boot FAT after we release the locks and allocates its own
# clusters there (the "System Volume Information" folder). A handful of clusters
# of drift between the info sector and the FAT is therefore expected.
OS_DRIFT_CLUSTERS = 64


def _write_pin_file(fs, path, data, warnings):
    try:
        fs.write_file(path, data)
        return True
    except FatError as exc:
        warnings.append(f"could not write {path}: {exc}")
        return False


def patch_boot_partition(stream, model_slug, base=None, size=None):
    """Pin `model_slug` on the flashed target.

    `base`/`size` describe the FAT partition when it is already known (e.g.
    a standalone boot-FAT image); otherwise the boot partition is located
    through the GPT of the flashed target.
    """
    if base is not None or size is not None:
        boot = {"name": "boot", "offset": base or 0, "size": size or 0}
    else:
        boot = find_boot_fat(stream)
    fs = FatFS(stream, base=boot["offset"], size=boot["size"] or None)
    warnings = []

    # knulli.device: read current value and rewrite.
    current = ""
    entry = fs.find("knulli.device")
    if entry:
        current = fs.read_file("knulli.device").decode("utf-8").strip()
    _write_pin_file(fs, "knulli.device", f"{model_slug}\n".encode(), warnings)

    # knulli.env: the lines U-Boot and the boot script expect.
    logo = logo_for(model_slug)
    env = f"knulli_device={model_slug}\n"
    if logo:
        env += f"knulli_logo=bootlogo-{logo}.bmp\n"
    _write_pin_file(fs, "knulli.env", env.encode(), warnings)

    # extlinux/extlinux.conf: flip the default entry to the chosen board.
    entry = fs.find("extlinux/extlinux.conf")
    if entry:
        conf = fs.read_file("extlinux/extlinux.conf")
        if re.search(rb"^default ", conf, re.MULTILINE):
            conf = re.sub(rb"^default .*$", f"default {model_slug}".encode(),
                          conf, count=1, flags=re.MULTILINE)
            _write_pin_file(fs, "extlinux/extlinux.conf", conf, warnings)
        else:
            warnings.append("extlinux.conf has no 'default' line; left untouched")
    else:
        warnings.append("no extlinux/extlinux.conf on this image (device-specific "
                        "build?); extlinux default not patched")

    # boot/knulli.board is updated by boot0 from knulli.device; mirror it if present.
    if fs.find("boot/knulli.board"):
        _write_pin_file(fs, "boot/knulli.board", f"{model_slug}\n".encode(), warnings)

    return {
        "boot_partition": boot,
        "previous_device": current,
        "model": model_slug,
        "warnings": warnings,
    }


def verify_boot_partition(stream, base=None, size=None, model=None):
    """Self-check a (patched) boot FAT without an external FAT checker.

    Windows has no `fsck.vfat`/`fsck_msdos`, so the assertions that used to
    depend on the platform checker are done here instead: the boot sector and
    info sector signatures, the info-sector free-cluster count, and that every
    cluster of every pin file lies inside the partition. Returns
    {"ok": bool, "problems": [...], "free": int, "expected": int}.
    """
    if base is not None or size is not None:
        boot = {"name": "boot", "offset": base or 0, "size": size or 0}
    else:
        boot = find_boot_fat(stream)
    fs = FatFS(stream, base=boot["offset"], size=boot["size"] or None)
    problems = []
    notes = []

    boot_sector = fs._read_sector(0)
    if boot_sector[510:512] != b"\x55\xAA":
        problems.append("boot sector signature 0x55AA missing")
    if boot_sector[66] != 0x29:
        problems.append("extended BPB signature 0x29 missing")

    info_sector = struct.unpack_from("<H", boot_sector, 48)[0]
    free = expected = None
    if info_sector:
        info = fs._read_sector(info_sector)
        if info[0:4] != b"RRaA":
            problems.append(f"info sector at {info_sector} is missing the 'RRaA' magic")
        else:
            free = struct.unpack("<I", info[488:492])[0]
            # Count the allocated entries straight out of the FAT already held in
            # memory: on a 5 GiB boot partition that is 1.3 million entries, and
            # re-reading a sector per entry would take minutes.
            entries = memoryview(fs.fat).cast("I")[: fs.total_clusters]
            used = sum(1 for entry in entries[2:] if entry)
            expected = fs.total_clusters - 2 - used
            if free != expected:
                # Windows mounts the boot FAT as soon as the write locks are
                # released and allocates its own clusters there (the "System
                # Volume Information" folder), without keeping the info sector
                # up to date. A small drift is therefore normal; a larger one
                # means the FAT really is inconsistent.
                drift = expected - free
                if abs(drift) <= OS_DRIFT_CLUSTERS:
                    notes.append(
                        f"info sector free count is {free}, the FAT implies {expected} "
                        f"(Windows allocated {drift} clusters after the flash)"
                    )
                else:
                    problems.append(
                        f"info sector free-cluster count is {free}, should be {expected}"
                    )
    else:
        problems.append("boot sector does not point at an info sector")

    last_cluster = fs.total_clusters - 1
    for path, required in (("knulli.device", True), ("knulli.env", True),
                           ("extlinux/extlinux.conf", False)):
        entry = fs.find(path)
        if entry is None:
            if required:
                problems.append(f"{path} is not present on the boot partition")
            else:
                notes.append(f"{path} is absent (device-specific build)")
            continue
        chain = fs.cluster_chain(entry.cluster)
        if any(c > last_cluster for c in chain):
            problems.append(f"{path} has a cluster chain outside the partition")
        if entry.size and not chain:
            problems.append(f"{path} is non-empty but has no data clusters")

    for copy in range(fs.num_fats):
        start = fs.base + (fs.reserved + copy * fs.fat_size) * fs.byts_per_sec
        stream.seek(start)
        head = stream.read(8)
        if len(head) < 8 or struct.unpack("<II", head)[0] < FAT32_MARKER:
            problems.append(f"FAT copy {copy} has no cluster-0 reserved entry")

    if model:
        try:
            device = fs.read_file("knulli.device").decode("utf-8").strip()
            if device != model:
                problems.append(f"knulli.device reads {device!r}, expected {model!r}")
        except Exception as exc:
            problems.append(f"could not read knulli.device: {exc}")

    return {"ok": not problems, "problems": problems, "notes": notes,
           "free": free, "expected": expected, "boot_partition": boot}


def show_boot_partition_state(stream, base=None, size=None):
    """Read back knulli.device / knulli.env / extlinux default for display."""
    if base is not None or size is not None:
        boot = {"name": "boot", "offset": base or 0, "size": size or 0}
    else:
        boot = find_boot_fat(stream)
    fs = FatFS(stream, base=boot["offset"], size=boot["size"] or None)
    state = {"boot_partition": boot}
    for key, path in (("knulli.device", "knulli.device"), ("knulli.env", "knulli.env"),
                      ("extlinux_default", "extlinux/extlinux.conf")):
        try:
            data = fs.read_file(path).decode("utf-8", "replace")
        except Exception:
            data = ""
        if key == "extlinux_default":
            m = re.search(r"^default (.*)$", data, re.MULTILINE)
            state[key] = m.group(1) if m else "(none)"
        else:
            state[key] = data.strip()
    return state
