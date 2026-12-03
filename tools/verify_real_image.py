"""Offline acceptance check against a real knulli image (no hardware needed).

Copies a decompressed knulli .img, patches the board pin into its boot FAT, then
asserts that:

  * the boot FAT still passes the platform's FAT checker
    (fsck.vfat on Linux, fsck_msdos on macOS)
  * the info-sector free-cluster count is self-consistent
  * not one byte changed outside the boot partition (the bootloader blocks and
    the boot-package.fex region are untouched)

Usage:
  .venv/bin/python tools/verify_real_image.py --image /path/to/knulli-h700.img
  .venv/bin/python tools/verify_real_image.py --image img.gz   # gunzips first
"""

from __future__ import annotations

import argparse
import gzip
import os
import shutil
import struct
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from burner.bootpatch import patch_boot_partition
from burner.gpt import find_boot_fat

CHUNK = 1 << 22


def gunzip(src, dst):
    with gzip.open(src, "rb") as f, open(dst, "wb") as out:
        shutil.copyfileobj(f, out, CHUNK)
    return dst


def fat_checker():
    return ["fsck_msdos", "-n"] if sys.platform == "darwin" else ["fsck.vfat", "-n"]


def extract_boot_fat(image, boot, out_path):
    with open(image, "rb") as fh, open(out_path, "wb") as out:
        fh.seek(boot["offset"])
        remaining = boot["size"]
        while remaining:
            block = fh.read(min(CHUNK, remaining))
            if not block:
                break
            out.write(block)
            remaining -= len(block)


def allocated_clusters(fat_path, reserved, fat_size, data_clusters):
    """Count non-zero FAT entries by streaming the first FAT copy."""
    allocated = 0
    fat_bytes = fat_size * 512
    with open(fat_path, "rb") as f:
        f.seek(reserved * 512)
        done = 0
        while done < fat_bytes:
            block = f.read(min(CHUNK, fat_bytes - done))
            if not block:
                break
            done += len(block)
            n = len(block) // 4
            entries = struct.unpack("<%dI" % n, block[: n * 4])
            base = (done - len(block)) // 4
            for i, value in enumerate(entries):
                cluster = base + i
                if 2 <= cluster < data_clusters + 2 and value:
                    allocated += 1
    return allocated


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True, help="decompressed knulli .img (or .img.gz)")
    parser.add_argument("--model", default="rg-cubexx")
    parser.add_argument("--workdir", default=None, help="where to put the scratch copy")
    args = parser.parse_args()

    workdir = args.workdir or tempfile.mkdtemp(prefix="knulli-verify-")
    os.makedirs(workdir, exist_ok=True)
    image = args.image
    if image.endswith(".gz"):
        image = gunzip(image, os.path.join(workdir, "image.img"))
    patched = os.path.join(workdir, "patched.img")
    fat_path = os.path.join(workdir, "bootfat.bin")

    with open(image, "rb") as src, open(patched, "wb") as dst:
        while True:
            block = src.read(CHUNK)
            if not block:
                break
            dst.write(block)

    with open(patched, "r+b") as fh:
        boot = find_boot_fat(fh)
        result = patch_boot_partition(fh, args.model)
    extract_boot_fat(patched, boot, fat_path)

    print("boot partition:", boot["name"], "offset", boot["offset"], "size", boot["size"])
    print("patch:", result)

    with open(fat_path, "rb") as f:
        bp = f.read(512)
        info = f.read(512)

    free = struct.unpack_from("<I", info, 488)[0]
    total = struct.unpack_from("<I", bp, 32)[0]
    reserved = struct.unpack_from("<H", bp, 14)[0]
    nfats = bp[16]
    fat_size = struct.unpack_from("<I", bp, 36)[0]
    spc = bp[13]
    data_clusters = (total - reserved - nfats * fat_size) // spc
    used = allocated_clusters(fat_path, reserved, fat_size, data_clusters)
    expected = data_clusters - used

    print(f"info sector: free={free} expected={expected} (data clusters {data_clusters}, used {used})")
    ok = free == expected

    checker = fat_checker()
    if shutil.which(checker[0]):
        proc = subprocess.run([*checker, fat_path], capture_output=True, text=True)
        print(f"{checker[0]} exit {proc.returncode}: {proc.stdout.strip()[:300]}")
        ok = ok and proc.returncode == 0
    else:
        print(f"{checker[0]} not available on this platform; skipping the FAT check")

    changed = 0
    with open(image, "rb") as a, open(patched, "rb") as b:
        pos = 0
        while True:
            ca = a.read(CHUNK)
            cb = b.read(CHUNK)
            if not ca:
                break
            if pos + len(ca) <= boot["offset"] or pos >= boot["offset"] + boot["size"]:
                changed += sum(1 for x, y in zip(ca, cb) if x != y)
            pos += len(ca)
    print(f"bytes changed outside the boot partition: {changed}")
    ok = ok and changed == 0

    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
