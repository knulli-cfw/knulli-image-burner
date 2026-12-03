import os
import struct
import tempfile

from burner.bootpatch import (
    patch_boot_partition,
    show_boot_partition_state,
    verify_boot_partition,
)
from fixture_fat import fsck_ok, make_knulli_fat, seed_knulli_boot_files


def test_patch_updates_existing_pin_files():
    with tempfile.TemporaryDirectory() as tmp:
        path = make_knulli_fat(os.path.join(tmp, "boot.vfat"))
        seed_knulli_boot_files(path)
        with open(path, "r+b") as fh:
            result = patch_boot_partition(fh, "rg35xx-plus", base=0)
        assert result["previous_device"] == "rg40xx-v"
        assert result["warnings"] == []
        with open(path, "rb") as fh:
            state = show_boot_partition_state(fh, base=0)
        assert state["knulli.device"] == "rg35xx-plus"
        assert "knulli_device=rg35xx-plus" in state["knulli.env"]
        assert "bootlogo-640x480.bmp" in state["knulli.env"]
        assert state["extlinux_default"] == "rg35xx-plus"
        assert fsck_ok(path)


def test_patch_creates_missing_pin_files():
    """Device-specific knulli builds have no pin files: the patcher must
    create them inside the partition and stay fsck-clean."""
    with tempfile.TemporaryDirectory() as tmp:
        path = make_knulli_fat(os.path.join(tmp, "boot.vfat"))
        with open(path, "r+b") as fh:
            result = patch_boot_partition(fh, "rg40xx-h", base=0)
        assert any("extlinux" in w for w in result["warnings"])
        with open(path, "rb") as fh:
            state = show_boot_partition_state(fh, base=0)
        assert state["knulli.device"] == "rg40xx-h"
        assert "knulli_device=rg40xx-h" in state["knulli.env"]
        assert fsck_ok(path)


def test_select_is_no_op_via_cli_validation():
    from burner.cli import main
    import sys

    # 'select' never reaches patch_boot_partition (the CLI skips it), but
    # confirm an unknown slug is rejected.
    try:
        main(["flash", "--image", "/nonexistent.img", "--target-file",
             "/tmp/x.bin", "--model", "rg9999"])
    except SystemExit as exc:
        assert "unknown model" in str(exc)
    else:
        raise AssertionError("unknown model should be rejected")


def test_self_check_passes_on_a_patched_partition():
    """The reader-side assertions that replace fsck on Windows."""
    with tempfile.TemporaryDirectory() as tmp:
        path = make_knulli_fat(os.path.join(tmp, "boot.vfat"))
        seed_knulli_boot_files(path)
        with open(path, "r+b") as fh:
            patch_boot_partition(fh, "rg28xx", base=0)
            check = verify_boot_partition(fh, base=0, model="rg28xx")
        assert check["ok"], check["problems"]
        assert check["free"] == check["expected"]


def test_self_check_catches_a_wrong_free_cluster_count():
    with tempfile.TemporaryDirectory() as tmp:
        path = make_knulli_fat(os.path.join(tmp, "boot.vfat"))
        seed_knulli_boot_files(path)
        with open(path, "r+b") as fh:
            patch_boot_partition(fh, "rg35xx-h", base=0)
            # break the info sector far beyond what the OS can explain
            fh.seek(512)
            info = bytearray(fh.read(512))
            struct.pack_into("<I", info, 488, struct.unpack("<I", info[488:492])[0] + 5000)
            fh.seek(512)
            fh.write(bytes(info))
            check = verify_boot_partition(fh, base=0, model="rg35xx-h")
        assert not check["ok"]
        assert any("free-cluster" in problem for problem in check["problems"])


def test_self_check_tolerates_clusters_windows_allocates():
    """After the flash Windows mounts the boot FAT and writes its own
    "System Volume Information" clusters without updating the info sector.
    A few clusters of drift must not fail the self-check."""
    with tempfile.TemporaryDirectory() as tmp:
        path = make_knulli_fat(os.path.join(tmp, "boot.vfat"))
        seed_knulli_boot_files(path)
        with open(path, "r+b") as fh:
            patch_boot_partition(fh, "rg35xx-h", base=0)
            # pretend Windows allocated 3 clusters and left the info sector alone
            fh.seek(512)
            info = bytearray(fh.read(512))
            struct.pack_into("<I", info, 488, struct.unpack("<I", info[488:492])[0] - 3)
            fh.seek(512)
            fh.write(bytes(info))
            check = verify_boot_partition(fh, base=0, model="rg35xx-h")
        assert check["ok"], check["problems"]
        assert any("free count" in note for note in check["notes"])


def test_self_check_catches_a_cluster_chain_outside_the_partition():
    with tempfile.TemporaryDirectory() as tmp:
        path = make_knulli_fat(os.path.join(tmp, "boot.vfat"))
        with open(path, "r+b") as fh:
            patch_boot_partition(fh, "rg40xx-v", base=0)
        # Shrink the declared partition below where the data clusters live: the
        # check must complain rather than silently accept the chain.
        with open(path, "rb") as fh:
            check = verify_boot_partition(fh, base=0, size=8 * 1024 * 1024)
        assert not check["ok"]
        assert any("outside the partition" in problem for problem in check["problems"])
