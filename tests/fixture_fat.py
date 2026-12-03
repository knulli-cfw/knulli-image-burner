"""Build a FAT32 volume with the exact knulli boot-FAT geometry.

knulli boot FATs are authored by the knulli build with a nonstandard BPB
arrangement (verified byte-by-byte against real knulli images):
  - @14 reserved sectors (32), @16 FAT count (2, 32-bit)
  - @32 logical volume sectors, @36 FAT size (8176 sectors), @44 root cluster (2)
  - info sector at 1: "RRaA" @0, "rrAa" @484, free clusters @488, used @492
  - LFN entries: order byte @0 (0x40 flag on the highest-order chunk),
    attribute @11, checksum @13, characters at 1,3,5,7,9 / 14..24 / 28,30

mkfs.vfat does not exist on macOS, so tests use this pure-Python fixture; the
platform's own FAT checker validates the result (fsck_msdos on macOS,
fsck.vfat on Linux, skipped on Windows).
"""

import shutil
import struct
import subprocess
import sys

BPS = 512
SPC = 8
RESERVED = 32
NFATS = 2
FAT_SECTORS = 8176
EOC1 = 0x0FFFFFF8
EOC2 = 0x0FFFFFFF

# Logical cluster space described by the knulli FAT metadata.
LOGICAL_TOTAL_SECTORS = 8388576
DATA_CLUSTERS = (LOGICAL_TOTAL_SECTORS - RESERVED - NFATS * FAT_SECTORS) // SPC


def lfn_checksum(sfn11):
    s = sfn11[0]
    for ch in sfn11[1:11]:
        s = ((s << 7) + (s >> 1) + ch) & 0xFF
    return s


def knulli_lfn_entries(name, short11):
    """LFN entry bytes in knulli order (highest chunk first)."""
    blocks = (len(name) + 12) // 13
    chk = lfn_checksum(short11)
    out = []
    for k in range(blocks - 1, -1, -1):
        entry = bytearray(32)
        entry[0] = (k + 1) | (0x40 if k == blocks - 1 else 0)
        entry[11] = 0x0F
        entry[13] = chk
        chunk = list(name[k * 13:(k + 1) * 13])
        entry_chunk = chunk + ["\x00"] * (13 - len(chunk))
        for pos, ch in zip((1, 3, 5, 7, 9, 14, 16, 18, 20, 22, 24, 28, 30), entry_chunk):
            struct.pack_into("<H", entry, pos, ord(ch))
        out.append(bytes(entry))
    return out


def short_entry(sfn11, attr, cluster, size):
    e = bytearray(32)
    e[0:11] = sfn11
    e[11] = attr
    e[20:22] = struct.pack("<H", (cluster >> 16) & 0xFFFF)
    e[26:28] = struct.pack("<H", cluster & 0xFFFF)
    e[28:32] = struct.pack("<I", size)
    return bytes(e)


def make_knulli_fat(path):
    """Build a knulli-geometry FAT: boot+info sector, 2 FATs (8176 sectors),
    root directory at cluster 2 (sector 16384), file data clusters 3+."""
    image = bytearray((RESERVED + NFATS * FAT_SECTORS + SPC * 12) * BPS)

    boot = bytearray(512)
    boot[0:3] = b"\xeb\x58\x90"
    boot[3:11] = b"mkfs.fat"
    struct.pack_into("<H", boot, 11, BPS)
    boot[13] = SPC
    struct.pack_into("<H", boot, 14, RESERVED)
    struct.pack_into("<I", boot, 16, NFATS)
    struct.pack_into("<I", boot, 20, 0xF800)  # knulli writes this legacy field
    struct.pack_into("<I", boot, 32, LOGICAL_TOTAL_SECTORS)
    struct.pack_into("<I", boot, 36, FAT_SECTORS)
    struct.pack_into("<I", boot, 44, 2)
    struct.pack_into("<H", boot, 48, 1)
    struct.pack_into("<H", boot, 50, 6)
    # Extended BPB fields: fsck.fat only looks at the boot-sector label when
    # the signature is 0x29, and it rejects an all-zero label. knulli carries
    # "KNULLI" here, so the fixture does the same.
    boot[64] = 0x80            # knulli's logical drive number byte
    boot[65] = 0x00            # boot flags: clean, not dirty
    boot[66] = 0x29            # extended BPB signature (fsck reads the label here)
    struct.pack_into("<I", boot, 67, 0x849C368F)  # serial number
    boot[71:82] = b"KNULLI     "
    boot[82:90] = b"FAT32   "
    boot[510:512] = b"\x55\xAA"

    info = bytearray(512)
    info[0:4] = b"RRaA"
    info[484:488] = b"rrAa"
    struct.pack_into("<I", info, 488, DATA_CLUSTERS - 1)  # free = data clusters - root
    struct.pack_into("<I", info, 492, 0)          # highest allocated cluster
    info[510:512] = b"\x55\xAA"

    fat = bytearray(FAT_SECTORS * BPS)
    struct.pack_into("<I", fat, 0, EOC1)
    struct.pack_into("<I", fat, 4, EOC2)
    struct.pack_into("<I", fat, 8, EOC1)  # root cluster 2 terminates

    image[0:512] = boot
    image[512:1024] = info
    image[6 * BPS:7 * BPS] = boot  # backup boot sector (boot sector @50 says 6)
    for i in range(NFATS):
        off = (RESERVED + i * FAT_SECTORS) * BPS
        image[off:off + len(fat)] = fat

    # knulli's boot FAT carries a volume-label dentry in the root directory
    # ("KNULLI     ", attr 0x08) that matches the boot sector label; fsck.fat
    # complains if the boot sector has a label and the root directory does not.
    label = bytearray(32)
    label[0:11] = b"KNULLI     "
    label[11] = 0x08
    image[(RESERVED + NFATS * FAT_SECTORS) * BPS:(RESERVED + NFATS * FAT_SECTORS) * BPS + 32] = label

    with open(path, "wb") as fh:
        fh.write(image)
        # The BPB declares a 5 GiB volume; fsck.fat insists on being able to
        # read the last declared sector. The padding is sparse, so the fixture
        # still only occupies the handful of megabytes it actually writes.
        fh.seek(LOGICAL_TOTAL_SECTORS * BPS - 1)
        fh.write(b"\x00")
    return path


def fsck_ok(path):
    """Validate a FAT volume with the platform's own FAT checker.

    macOS ships fsck_msdos, Linux has fsck.vfat (dosfstools); Windows has no
    equivalent command-line checker, so the assertion is skipped there and the
    reader-side assertions in the tests still cover the structure.
    """
    cmd = ["fsck_msdos", "-n", path] if sys.platform == "darwin" else ["fsck.vfat", "-n", path]
    if not shutil.which(cmd[0]):
        return True
    result = subprocess.run(cmd, capture_output=True, text=True)
    return result.returncode == 0


EXTLINUX_CONF = (b"# knulli H700: one image, one entry per device; \"default\" selects the board\n"
                 b"default rg40xx-v\n"
                 b"timeout 0\n\n"
                 b"label rg35xx-plus\n"
                 b"  kernel /Image\n"
                 b"  initrd /initrd\n"
                 b"  fdt /dtb/sun50i-h700-anbernic-rg35xx-plus.dtb\n"
                 b"  append loglevel=3 console=ttyS0,115200 rootwait\n")
ENV_CONTENT = b"knulli_device=rg40xx-v\nknulli_logo=bootlogo-640x480.bmp\n"


def seed_knulli_boot_files(path):
    """Write knulli.device/knulli.env/extlinux/extlinux.conf/boot/knulli.board
    through the FatFS writer (round-trip test happens in test_fatfs.py)."""
    from burner.fatfs import FatFS

    with open(path, "r+b") as fh:
        fs = FatFS(fh)
        fs.write_file("knulli.device", b"rg40xx-v\n")
        fs.write_file("knulli.env", ENV_CONTENT)
        fs.write_file("extlinux/extlinux.conf", EXTLINUX_CONF)
        fs.write_file("boot/knulli.board", b"rg40xx-v\n")
        fh.flush()
