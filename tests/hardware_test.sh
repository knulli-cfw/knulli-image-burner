#!/usr/bin/env bash
# Real-card acceptance test for knulli image burner (M5).
#
# Run as:  sudo ./hardware_test.sh
# or:      pkexec ./hardware_test.sh
#
# Overwrites the target card. Override via env vars:
#   TARGET=/dev/sdh
#   IMAGE=/opt/fdata/knulli/rework-knulli-linux/knulli-linux/output/h700/images/knulli/images/h700/knulli-h700-devel-608f2ee-20261201.img.gz
#   MODEL=rg40xx-v
#   VERIFY=0        # skip the slow read-back verification pass
#   BURNER=/opt/fdata/burner/dist/knulli-burner

set -euo pipefail

TARGET=${TARGET:-/dev/sdh}
IMAGE=${IMAGE:-/opt/fdata/knulli/rework-knulli-linux/knulli-linux/output/h700/images/knulli/images/h700/knulli-h700-devel-608f2ee-20261201.img.gz}
MODEL=${MODEL:-rg40xx-v}
VERIFY=${VERIFY:-1}
BURNER=${BURNER:-/opt/fdata/burner/dist/knulli-burner}
WORK=${WORK:-/opt/fdata/burner-test}
PY=${PY:-/opt/fdata/burner/.venv/bin/python}

PASS=0; FAIL=0
report() {
    if [ "$1" = 0 ]; then PASS=$((PASS+1)); echo "  PASS: $2";
    else FAIL=$((FAIL+1)); echo "  FAIL: $2"; fi
}

echo "=== knulli burner real-card test ==="
echo "Target: $TARGET   Image: $IMAGE   Model: $MODEL"

# ---------------------------------------------------------------- 0. safety
if [ ! -e "$TARGET" ]; then
    echo "ERROR: $TARGET does not exist"; exit 1
fi
name=$(basename "$TARGET")
size=$(( $(head -1 /sys/block/"$name"/size) * 512 ))
if [ "$size" -lt $((16 * 1024**3)) ]; then
    echo "ERROR: card is smaller than 16 GB"; exit 1
fi
echo "Card: $TARGET ($name), $((size / 1024 / 1024 / 1024)) GB"

if grep -q "^$TARGET" /proc/mounts; then
    echo "Card is mounted — unmounting (scoped to this device only):"
    if $BURNER unmount --device "$TARGET"; then
        report 0 "target unmounted"
    else
        report 1 "could not unmount target"
    fi
fi

# ---------------------------------------------------------------- 1. flash
echo "=== 1. Flash (stream + read-back verify) ==="
VERIFY_FLAG=""
if [ "$VERIFY" = 0 ]; then VERIFY_FLAG="--no-verify"; fi
if timeout 1800 $BURNER flash --image "$IMAGE" --target "$TARGET" \
        --model "$MODEL" --countdown 5 $VERIFY_FLAG; then
    report 0 "flash + verification finished"
else
    report 1 "flash or verification failed"
fi

# ---------------------------------------------------------------- 2. boot FAT on card
echo "=== 2. Boot partition on the card ==="
OFFSET=$(PYTHONPATH=/opt/fdata/burner/src "$PY" -c "
from burner.gpt import find_boot_fat
print(find_boot_fat(open('$TARGET','rb'))['offset'])")
BPSIZE=$(PYTHONPATH=/opt/fdata/burner/src "$PY" -c "
from burner.gpt import find_boot_fat
print(find_boot_fat(open('$TARGET','rb'))['size'])")
dd if="$TARGET" of="$WORK/card_boot.vfat" bs=1M skip=$((OFFSET / 1048576)) count=$((BPSIZE / 1048576)) status=none
if timeout 300 fsck.vfat -n "$WORK/card_boot.vfat" > "$WORK/card_fsck.out" 2>&1; then
    if grep -iq "wrong\|bad\|unexpected\|difference" "$WORK/card_fsck.out"; then
        report 1 "fsck reported problems: $(cat "$WORK/card_fsck.out")"
    else
        report 0 "boot FAT is fsck-clean after patching"
    fi
else
    report 1 "fsck could not check the boot FAT (exit $?): $(cat "$WORK/card_fsck.out")"
fi

if PYTHONPATH=/opt/fdata/burner/src timeout 60 "$PY" - "$WORK/card_boot.vfat" "$MODEL" <<'EOF'
import sys, re
from burner.fatfs import FatFS
path, model = sys.argv[1], sys.argv[2]
fs = FatFS(open(path, "rb"))
dev = fs.read_file("knulli.device").decode().strip()
env = fs.read_file("knulli.env").decode()
conf = fs.read_file("extlinux/extlinux.conf").decode()
default = re.search(r"^default (.*)$", conf, re.MULTILINE).group(1)
print(f"  knulli.device = {dev}")
print(f"  knulli.env    = {env.splitlines()[0]}")
print(f"  extlinux default = {default}")
sys.exit(0 if dev == model and default == model and f"knulli_device={model}" in env else 1)
EOF
then
    report 0 "pinned model readable from the card"
else
    report 1 "pinned files missing or wrong on the card"
fi

# ---------------------------------------------------------------- 3. untouched regions
echo "=== 3. Original image regions are byte-identical ==="
# LBA 0 (protective MBR size) and LBA 1 (primary GPT header) are rewritten on
# purpose when the burner fits the GPT to the card; they are checked in step 4.
card_head=$(head -c 37748736 "$TARGET" | tail -c +1025 | sha256sum | cut -d' ' -f1)
img_head=$(gzip -dc "$IMAGE" | head -c 37748736 | tail -c +1025 | sha256sum | cut -d' ' -f1)
if [ "$card_head" = "$img_head" ]; then
    report 0 "LBA 2 up to the boot FAT (boot0 slots, GPT array, boot package) matches the source image"
else
    report 1 "bootloader region differs ($card_head vs $img_head)"
fi

# ---------------------------------------------------------------- 4. GPT sanity
echo "=== 4. GPT partition table valid on the card ==="
if PYTHONPATH=/opt/fdata/burner/src timeout 60 "$PY" - "$TARGET" <<'EOF'
import sys
from burner.devices import device_size
from burner.gpt import find_boot_fat, gpt_status
fh = open(sys.argv[1], "rb")
status = gpt_status(fh, device_size(sys.argv[1]) or None)
for problem in status["problems"]:
    print("  problem:", problem)
bp = find_boot_fat(fh)
print(" ", bp)
sys.exit(0 if status["ok"] and bp["name"] == "boot-resource" else 1)
EOF
then
    report 0 "primary + backup GPT valid (backup at the end of the card), boot-resource found"
else
    report 1 "boot-resource partition not found on the card"
fi

echo
echo "=== Results: $PASS passed, $FAIL failed ==="
if [ "$FAIL" = 0 ]; then
    echo "Next: put the card in the $MODEL device and confirm it boots straight"
    echo "into that panel (no chooser screen)."
fi
exit $FAIL
