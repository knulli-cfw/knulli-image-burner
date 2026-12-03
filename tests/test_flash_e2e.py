import os
import tempfile

import pytest

from burner.bootpatch import patch_boot_partition, show_boot_partition_state
from burner.gpt import find_boot_fat
from burner.writer import flash, verify
from fixture_fat import fsck_ok

# A real, decompressed knulli H700 image is the ideal end-to-end fixture.
# Set KNULLI_TEST_IMAGE to a .img (already gunzipped); otherwise the known
# local fixtures are tried in order.
DEFAULT_IMAGES = (
    "/private/var/folders/6w/kkbnj8jd40724hd58nkm609r0000gn/T/opencode/knulli_full.bin",
    "/opt/fdata/burner-test/knulli-devel.img",
)
IMG = os.environ.get("KNULLI_TEST_IMAGE") or next(
    (p for p in DEFAULT_IMAGES if os.path.exists(p)), ""
)


@pytest.mark.skipif(not os.path.exists(IMG) or os.path.getsize(IMG) < 100 * 1024 * 1024,
                    reason="decompressed knulli test image not available")
def test_flash_patch_verify_on_real_image():
    with tempfile.TemporaryDirectory() as tmp:
        target = os.path.join(tmp, "burned.bin")

        with open(IMG, "rb") as src, open(target, "wb") as dst:
            written, records = flash(src, dst)

        with open(target, "rb") as dst:
            failures = verify(dst, records)
            assert not failures, f"verification failed at {failures[:5]}"
            boot = find_boot_fat(dst)
            assert boot["size"] > 100 * 1024 * 1024

        with open(target, "r+b") as dst:
            result = patch_boot_partition(dst, "rg40xx-h")
            assert result["model"] == "rg40xx-h"

        with open(target, "rb") as dst:
            state = show_boot_partition_state(dst)
            assert state["knulli.device"] == "rg40xx-h"
            assert "knulli_device=rg40xx-h" in state["knulli.env"]

        # The patched boot FAT region must still be a valid FAT volume.
        fat_path = os.path.join(tmp, "bootfat.bin")
        with open(IMG, "rb") as src, open(fat_path, "wb") as out:
            src.seek(boot["offset"])
            out.write(src.read(boot["size"]))
        assert fsck_ok(fat_path), f"boot FAT failed the platform fsck: {fat_path}"


def test_verify_detects_and_repairs_corruption():
    """Simulates an SD reader glitch: corrupt one byte in the written target,
    verify must flag the exact chunk, and repair must rewrite it and pass."""
    import os
    from burner.writer import flash, verify, repair

    with tempfile.TemporaryDirectory() as tmp:
        img = os.path.join(tmp, "test.img")
        card = os.path.join(tmp, "card.bin")
        data = os.urandom(33_554_432)  # 32 MiB -> four 8 MiB chunks
        with open(img, "wb") as fh:
            fh.write(data)
        with open(img, "rb") as src, open(card, "wb") as dst:
            written, records = flash(src, dst)
        assert written == len(data) and len(records) == 4

        pos = 16 * 1024 * 1024 + 12345
        with open(card, "r+b") as dst:
            dst.seek(pos)
            current = dst.read(1)[0]
            dst.seek(pos)
            dst.write(bytes([(current + 1) % 256]))

        with open(card, "rb") as dst:
            failures = verify(dst, records, retries=0)
        assert len(failures) == 1 and failures[0][0] == 16 * 1024 * 1024

        with open(img, "rb") as src, open(card, "r+b") as dst:
            remaining = repair(src, dst, records, failures)
        assert not remaining
        with open(card, "rb") as dst:
            dst.seek(pos)
            assert dst.read(1) == data[pos:pos + 1]
