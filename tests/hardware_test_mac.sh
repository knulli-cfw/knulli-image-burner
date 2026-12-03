#!/bin/sh
# knulli-burner hardware acceptance test (macOS)
#
# Prerequisites:
#   - SD card inserted (find its disk number: diskutil list)
#   - Raw block-device access requires Full Disk Access:
#     System Settings -> Privacy & Security -> Full Disk Access ->
#     add Terminal (or the app you run knulli-burner from), then restart it.
#
# Override via environment: BIN, DISK, IMAGE, MODEL.
#
# Runs three checks:
#   1. byte-level patch of the existing knulli card, read back through the
#      macOS FAT driver (no re-flash, reversible)
#   2. full flash of a real knulli image with per-chunk SHA-256 verify
#   3. read-back of the pin files after the flash

set -eu

BIN=${BIN:-/Users/ctalon/Development/mlx/burner/.venv/bin/knulli-burner}
DISK=${DISK:-/dev/disk15}
IMAGE=${IMAGE:-/Volumes/Crucial X9/Firmwares/knulli-h700-rg40xx-h-gladiator-20250506.img.gz}
MODEL=${MODEL:-rg40xx-h}

echo "== devices =="
$BIN devices

echo
echo "== 1. patch the existing knulli card (byte-level FAT write, OS read-back) =="
$BIN unmount --device "$DISK" || true
sudo $BIN patch --device "$DISK" --model rg35xx-plus
diskutil mount "${DISK}s1" >/dev/null
echo "  macOS sees knulli.device = $(cat /Volumes/KNULLI/knulli.device)"
echo "  macOS sees knulli.env    = $(cat /Volumes/KNULLI/knulli.env)"
diskutil unmount "${DISK}s1" >/dev/null

echo
echo "== 2. full flash + verify + pin $MODEL =="
sudo $BIN flash --image "$IMAGE" --target "$DISK" --model "$MODEL" --countdown 5

echo
echo "== 3. read the pin files through the macOS FAT driver =="
if diskutil mount "${DISK}s1" >/dev/null 2>&1; then
    found=$(find /Volumes -maxdepth 2 -name knulli.device -print -quit)
    if [ -n "$found" ]; then
        dir=$(dirname "$found")
        echo "  knulli.device at $dir:"
        cat "$found"
        echo "  knulli.env:"
        cat "$dir/knulli.env"
        if grep -q "knulli_device=$MODEL" "$dir/knulli.env"; then
            echo "  OK: knulli.env pins $MODEL"
        else
            echo "  WARNING: knulli.env does not pin $MODEL"
        fi
    else
        echo "  (boot FAT mounted but no knulli.device -- check the FAT)"
    fi
    fsck_msdos -n "${DISK}s1" || true
else
    echo "  macOS could not mount the flashed boot FAT; the tool's own"
    echo "  read-back printed above is the authoritative check."
fi

echo
echo "Acceptance test finished."
