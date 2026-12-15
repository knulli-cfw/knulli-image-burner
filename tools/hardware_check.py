r"""Post-flash card inspection for the Windows acceptance test.

Run on a freshly flashed card (administrator, since the raw drive handle needs
it):

    python tools/hardware_check.py --device "\\.\PhysicalDrive4" \
        --image knulli-h700-universal-20260511.img.gz --model rg-cubexx \
        --json report.json

Prints a human-readable summary and writes the same facts as JSON so
tests/hardware_test.ps1 can assert on them. Checks:

  * the boot-resource FAT is found through the GPT (offset never hardcoded),
  * the boot-partition self-check passes (signatures, info-sector free count,
    cluster chains inside the partition),
  * the pinned files read back with the expected model,
  * the partition table is fully valid: primary header and entry-array CRCs,
    a backup GPT in the card's last sector, both describing the image's
    partitions, with the primary entry array where the image put it. A primary
    header pointing into the boot package (what Windows leaves behind when it
    "repairs" an image GPT) is a failure: the handheld stops at the U-Boot
    splash with it.
  * everything from LBA 2 up to the boot FAT is byte-identical to the source
    image (bootloader, boot0 slot at 8 KiB, entry array, boot package). LBA 0
    may differ only in the protective partition's size and LBA 1 only by the
    fitted backup location - the burner moves the backup GPT to the end of the
    card on purpose.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import sys

from burner.bootpatch import show_boot_partition_state, verify_boot_partition
from burner.devices import device_size
from burner.gpt import SECTOR, find_boot_fat, gpt_status, read_header
from burner.rawio import open_target_stream

HEAD_LIMIT = 37748736  # bootloader + boot-package.fex, before the boot FAT
BLOCK = 1 << 20
# LBA 0 (protective MBR size) and LBA 1 (primary header: alternate LBA, last
# usable LBA, CRC) are rewritten on purpose when the GPT is fitted to the card;
# they are checked structurally instead of byte by byte.
FITTED_LBAS = (0, 1)


def digest(fh, limit=HEAD_LIMIT):
    """SHA-256 of the first `limit` bytes of an open binary stream."""
    h = hashlib.sha256()
    remaining = limit
    while remaining > 0:
        block = fh.read(min(remaining, BLOCK))
        if not block:
            break
        h.update(block)
        remaining -= len(block)
    return h.hexdigest()


def compare_head(card, image, limit=HEAD_LIMIT):
    """Compare the start of the card with the source image sector by sector.

    Returns (identical_outside_fitted_sectors, differing_lbas).
    """
    diffs = []
    pos = 0
    while pos < limit:
        n = min(BLOCK, limit - pos)
        a = card.read(n)
        if not a:
            break
        image.seek(pos)
        b = image.read(n)
        if a != b:
            for i in range(0, len(a), SECTOR):
                if a[i:i + SECTOR] != b[i:i + SECTOR]:
                    diffs.append(pos // SECTOR + i // SECTOR)
        pos += len(a)
    outside = [lba for lba in diffs if lba not in FITTED_LBAS]
    return not outside, diffs


def check_mbr(card_mbr, image_mbr):
    """Only the protective partition's sector count (bytes 458-461) may differ."""
    a, b = bytearray(card_mbr), bytearray(image_mbr)
    a[458:462] = b[458:462] = bytes(4)
    return a == b


def check_partition_table(card, size, image_path=None):
    """Problems with the card's GPT (empty list when it is healthy)."""
    status = gpt_status(card, size)
    problems = list(status["problems"])
    if image_path and status["primary"].get("valid"):
        with open_image(image_path) as image:
            image.seek(0, 2)
            image_size = image.tell()
            source = read_header(image, 1, image_size)
            image.seek(0)
            image_mbr = image.read(SECTOR)
        if source.get("valid"):
            if status["primary"]["entry_lba"] != source["entry_lba"]:
                problems.append(
                    f"primary entry array at LBA {status['primary']['entry_lba']}, the "
                    f"image has it at LBA {source['entry_lba']}")
            if status["primary"]["entries"] != source["entries"]:
                problems.append("the card's partitions differ from the image's")
        card.seek(0)
        if not check_mbr(card.read(SECTOR), image_mbr):
            problems.append("protective MBR differs from the image beyond its size field")
    return status, problems


def open_image(path):
    return gzip.open(path, "rb") if path.endswith(".gz") else open(path, "rb")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--device", required=True, help=r'\\.\PhysicalDriveN')
    ap.add_argument("--image", help="source image to compare the head against")
    ap.add_argument("--model", help="board slug expected in knulli.device")
    ap.add_argument("--json", help="write the report to this file")
    args = ap.parse_args(argv)

    report = {"ok": True, "problems": [], "notes": []}

    # The geometry IOCTL is not implemented by every USB reader, so the size
    # SectorStream needs is taken from Get-Disk.
    size = device_size(args.device)
    def open_card():
        return open_target_stream(args.device, "rb", size=size)

    with open_card() as card:
        try:
            boot = find_boot_fat(card)
        except Exception as exc:
            report["ok"] = False
            report["problems"].append(f"GPT/boot FAT not readable: {exc}")
            boot = None

        image_for_gpt = args.image if args.image and os.path.exists(args.image) else None
        gpt, gpt_problems = check_partition_table(card, size, image_for_gpt)
        report["gpt_ok"] = not gpt_problems
        report["gpt_entry_lba"] = gpt["primary"].get("entry_lba")
        report["gpt_backup_lba"] = gpt["backup"].get("lba")

        if boot:
            report["boot_partition"] = boot
            report["gpt_partition_name"] = boot["name"]
            state = show_boot_partition_state(card)
            report["state"] = state
            check = verify_boot_partition(card, model=args.model)
            report["ok"] = report["ok"] and check["ok"]
            report["problems"] = report["problems"] + check["problems"]
            report["notes"] = check["notes"]
            report["free"] = check["free"]
            report["expected"] = check["expected"]
            report["pin_matches_model"] = (
                args.model is None or state["knulli.device"] == args.model
            )
            if not report["pin_matches_model"]:
                report["ok"] = False
                report["problems"].append(
                    f"knulli.device is {state['knulli.device']!r}, expected {args.model!r}"
                )

        if gpt_problems:
            report["ok"] = False
            report["problems"] += [f"partition table: {p}" for p in gpt_problems]

        if args.image and not os.path.exists(args.image):
            # -Image may be a release name that the burner downloaded into its
            # cache instead of a path; then there is nothing to compare against.
            report["notes"].append(
                f"source image {args.image!r} not found locally; head comparison skipped"
            )
        elif args.image:
            # Everything in front of the boot FAT: protective MBR, GPT, boot0
            # slots, boot package. The FAT itself is covered by the self-check.
            limit = boot["offset"] if boot else HEAD_LIMIT
            with open_image(args.image) as image:
                identical, diffs = compare_head(open_card(), image, limit)
            report["head_identical"] = identical
            report["head_differing_lbas"] = diffs[:50]
            if not identical:
                report["ok"] = False
                report["problems"].append(
                    f"first {limit} bytes differ from the source image at "
                    f"LBA {', '.join(str(lba) for lba in diffs[:20])} "
                    f"({len(diffs)} sectors)"
                )

    for key, value in report.items():
        if key in ("ok", "problems", "notes", "head_identical"):
            continue
        print(f"  {key}: {value}")
    for problem in report["problems"]:
        print(f"  problem: {problem}")
    for note in report["notes"]:
        print(f"  note:    {note}")
    print(f"  self-check: {'OK' if report['ok'] else 'PROBLEM'}")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2)

    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
