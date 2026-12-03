r"""The post-flash card inspector used by tests/hardware_test.ps1.

tools/hardware_check.py is a script, not a package module, so it is loaded by
path. The "card" here is a knulli-geometry FAT written by the fixture generator;
the real-card run additionally needs administrator rights.
"""

import importlib.util
import json
import pathlib
import sys

import pytest

from fixture_fat import make_knulli_fat, seed_knulli_boot_files


def load_tool():
    path = pathlib.Path(__file__).resolve().parent.parent / "tools" / "hardware_check.py"
    spec = importlib.util.spec_from_file_location("hardware_check", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["hardware_check"] = module
    spec.loader.exec_module(module)
    return module


FAT_LBA = 2048
ENTRY_LBA = 64          # not LBA 2: like knulli (LBA 160), the boot0 slot stays free
EXTRA_SECTORS = 8192    # the card is bigger than the image


def _gpt_image(fat):
    """Wrap a FAT volume in a GPT image: protective MBR, primary header at LBA 1,
    entry array at ENTRY_LBA, the FAT at FAT_LBA and the backup at the end."""
    import struct
    import zlib

    from burner.gpt import build_header, parse_header

    fat_sectors = len(fat) // 512
    total = FAT_LBA + fat_sectors + 33
    last = total - 1
    array = bytearray(128 * 128)
    array[0:16] = bytes(range(1, 17))
    struct.pack_into("<QQ", array, 32, FAT_LBA, FAT_LBA + fat_sectors - 1)
    array[56:56 + 26] = "boot-resource".encode("utf-16-le")
    array = bytes(array)

    def header(my, alt, entry_lba):
        h = bytearray(512)
        h[0:8] = b"EFI PART"
        struct.pack_into("<II", h, 8, 0x10000, 92)
        struct.pack_into("<QQQQ", h, 24, my, alt, ENTRY_LBA + 32, last - 33)
        struct.pack_into("<QIII", h, 72, entry_lba, 128, 128, zlib.crc32(array))
        return build_header(parse_header(bytes(h)))

    img = bytearray(total * 512)
    img[446 + 4] = 0xEE
    struct.pack_into("<II", img, 446 + 8, 1, last)
    img[510:512] = b"\x55\xAA"
    img[512:1024] = header(1, last, ENTRY_LBA)
    img[ENTRY_LBA * 512:ENTRY_LBA * 512 + len(array)] = array
    img[FAT_LBA * 512:FAT_LBA * 512 + len(fat)] = fat
    img[(last - 32) * 512:(last - 32) * 512 + len(array)] = array
    img[last * 512:] = header(last, 1, last - 32)
    return bytes(img)


@pytest.fixture()
def flashed(tmp_path):
    """(card, image): the image is the pinned fixture FAT inside a GPT; the
    card is that image flashed to a bigger card and fitted by the burner."""
    import os

    from burner.gpt import fit_gpt_to_disk

    source = make_knulli_fat(str(tmp_path / "boot.vfat"))
    seed_knulli_boot_files(source)
    os.truncate(source, (32 + 2 * 8176 + 8 * 12) * 512)
    from burner.bootpatch import patch_boot_partition

    with open(source, "r+b") as fh:
        patch_boot_partition(fh, "rg-cubexx")
    image = tmp_path / "image.img"
    image.write_bytes(_gpt_image(pathlib.Path(source).read_bytes()))
    card = tmp_path / "card.bin"
    card.write_bytes(image.read_bytes() + bytes(EXTRA_SECTORS * 512))
    with open(card, "r+b") as fh:
        assert fit_gpt_to_disk(fh, card.stat().st_size)["changed"]
    return str(card), str(image)


def test_card_report_is_clean(flashed, tmp_path):
    card, image = flashed
    tool = load_tool()
    report = tmp_path / "report.json"
    code = tool.main(["--device", card, "--image", image,
                      "--model", "rg-cubexx", "--json", str(report)])
    data = json.loads(report.read_text(encoding="utf-8"))
    assert code == 0, data["problems"]
    assert data["ok"] is True
    assert data["problems"] == []
    assert data["gpt_ok"] is True
    assert data["gpt_entry_lba"] == ENTRY_LBA
    assert data["head_identical"] is True
    # only the intentionally fitted sectors differ from the image
    assert data["head_differing_lbas"] == [0, 1]
    assert data["pin_matches_model"] is True
    assert data["free"] == data["expected"]
    assert data["state"]["knulli.device"] == "rg-cubexx"


def test_wrong_model_is_a_problem(flashed, capsys):
    card, _image = flashed
    tool = load_tool()
    code = tool.main(["--device", card, "--model", "rg35xx-h"])
    out = capsys.readouterr().out
    assert code == 1
    assert "self-check: PROBLEM" in out
    assert "expected 'rg35xx-h'" in out


def test_missing_source_image_is_a_note_not_a_failure(flashed, tmp_path, capsys):
    card, _image = flashed
    tool = load_tool()
    code = tool.main(["--device", card, "--image", str(tmp_path / "nope.img.gz"),
                      "--model", "rg-cubexx"])
    out = capsys.readouterr().out
    assert code == 0
    assert "head comparison skipped" in out
    assert "self-check: OK" in out


def test_digest_matches_a_known_head(flashed):
    import hashlib

    card, _image = flashed
    tool = load_tool()
    with open(card, "rb") as fh:
        head = fh.read(1024)
    assert tool.digest(open(card, "rb"), 1024) == hashlib.sha256(head).hexdigest()


def test_a_gpt_windows_rewrote_fails_the_check(flashed, capsys):
    r"""The shape found on a card that stopped at the U-Boot splash: the primary
    header was rewritten to point its entry array somewhere else (into the boot
    package on knulli) and the array was copied to LBA 2. That used to be
    reported as "expected"; it is the failure."""
    from burner.gpt import build_header, parse_header

    card, image = flashed
    with open(card, "r+b") as fh:
        fh.seek(ENTRY_LBA * 512)
        array = fh.read(128 * 128)
        fh.seek(2 * 512)
        fh.write(array)                       # Windows' copy at LBA 2..33
        fh.seek(512)
        hdr = parse_header(fh.read(512))
        fh.seek(512)
        fh.write(build_header(hdr, entry_lba=FAT_LBA - 32))  # points at garbage
    tool = load_tool()
    code = tool.main(["--device", card, "--image", image, "--model", "rg-cubexx"])
    out = capsys.readouterr().out
    assert code == 1
    assert "partition table: primary GPT: entry array CRC wrong" in out


def test_an_unfitted_backup_gpt_fails_the_check(flashed, capsys):
    """A byte-exact flash that was not fitted leaves the backup in the middle of
    the card - the state Windows goes on to "repair"."""
    import shutil

    card, image = flashed
    with open(card, "r+b") as fh:
        fh.seek(0)
        fh.write(pathlib.Path(image).read_bytes()[:1024])
    tool = load_tool()
    code = tool.main(["--device", card, "--image", image, "--model", "rg-cubexx"])
    assert code == 1
    assert "not at the end of the device" in capsys.readouterr().out


def test_the_boot0_slot_is_compared_too(flashed):
    """LBA 2-33 is no longer excluded: on knulli the boot0 copy lives at 8 KiB."""
    card, image = flashed
    with open(card, "r+b") as fh:
        fh.seek(16 * 512)
        fh.write(b"\x11" * 512)
    assert load_tool().main(["--device", card, "--image", image,
                             "--model", "rg-cubexx"]) == 1


def test_a_corrupted_boot_package_is_a_problem(flashed):
    """Anything between the GPT and the boot FAT (boot0, the boot package) must
    match the image byte for byte."""
    card, image = flashed
    with open(card, "r+b") as fh:
        fh.seek(1000 * 512)                  # between the entry array and the FAT
        fh.write(b"\x5a" * 512)
    tool = load_tool()
    code = tool.main(["--device", card, "--image", image, "--model", "rg-cubexx"])
    assert code == 1
