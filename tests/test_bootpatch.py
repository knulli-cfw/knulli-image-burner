import os
import tempfile

from burner.bootpatch import patch_boot_partition, show_boot_partition_state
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
