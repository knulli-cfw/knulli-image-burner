import os
import struct
import tempfile

from fixture_fat import (
    DATA_CLUSTERS,
    EXTLINUX_CONF,
    FAT_SECTORS,
    RESERVED,
    fsck_ok,
    knulli_lfn_entries,
    lfn_checksum,
    make_knulli_fat,
    seed_knulli_boot_files,
    short_entry,
)

from burner.fatfs import FatFS

ROOT_SECTOR = RESERVED + 2 * FAT_SECTORS  # cluster 2


def test_roundtrip_write_read():
    with tempfile.TemporaryDirectory() as tmp:
        path = make_knulli_fat(os.path.join(tmp, "boot.vfat"))
        seed_knulli_boot_files(path)
        with open(path, "rb") as fh:
            fs = FatFS(fh)
            assert fs.read_file("knulli.device") == b"rg40xx-v\n"
            assert fs.read_file("knulli.env").startswith(b"knulli_device=rg40xx-v")
            assert fs.read_file("extlinux/extlinux.conf") == EXTLINUX_CONF
            assert fs.read_file("boot/knulli.board") == b"rg40xx-v\n"
        assert fsck_ok(path)


def test_overwrite_grows_and_shrinks():
    with tempfile.TemporaryDirectory() as tmp:
        path = make_knulli_fat(os.path.join(tmp, "boot.vfat"))
        with open(path, "r+b") as fh:
            fs = FatFS(fh)
            fs.write_file("knulli.device", b"select\n")
            fs.write_file("knulli.device", b"rg-cubexx\n")
            fs.write_file("knulli.device", b"r\n")
            assert fs.read_file("knulli.device") == b"r\n"
            fh.flush()
        assert fsck_ok(path)


def test_multi_cluster_and_long_name():
    with tempfile.TemporaryDirectory() as tmp:
        path = make_knulli_fat(os.path.join(tmp, "boot.vfat"))
        payload = bytes(range(256)) * 100  # 25600 bytes spans several clusters
        with open(path, "r+b") as fh:
            fs = FatFS(fh)
            fs.write_file("some-very-long-boot-file.bin", payload)
            fh.flush()
        with open(path, "rb") as fh:
            fs = FatFS(fh)
            assert fs.read_file("some-very-long-boot-file.bin") == payload
        assert fsck_ok(path)


def test_parses_hand_written_knulli_lfn_entries():
    """Entries crafted exactly like a real knulli card (1-byte order, knulli
    character offsets) must be readable by the FAT parser."""
    with tempfile.TemporaryDirectory() as tmp:
        path = make_knulli_fat(os.path.join(tmp, "boot.vfat"))
        data = b"rg40xx-v\n"
        # knulli's real short name for knulli.device is "KNULLI  DEV" (11 bytes,
        # no dot); its LFN checksum is 0xdd on every card we have inspected.
        short11 = b"KNULLI  DEV"
        assert lfn_checksum(short11) == 0xDD
        entries = b"".join(knulli_lfn_entries("knulli.device", short11))
        entries += short_entry(short11, 0x20, 3, len(data))
        with open(path, "r+b") as fh:
            # slot 0 of the root directory is the "KNULLI" volume label written
            # by the fixture, so the crafted entries start in slot 1.
            fh.seek(ROOT_SECTOR * 512 + 32)
            fh.write(entries)
            fh.seek((ROOT_SECTOR + 8) * 512)  # cluster 3
            fh.write(data + b"\x00" * (4096 - len(data)))
            for fat in range(2):  # both FAT copies must agree
                fh.seek((RESERVED + fat * FAT_SECTORS) * 512 + 3 * 4)
                fh.write(struct.pack("<I", 0x0FFFFFFF))
            # Cluster 3 is now allocated, so the info sector's free count must
            # drop by one -- the same bookkeeping knulli's own tooling does.
            fh.seek(512)
            info = bytearray(fh.read(512))
            struct.pack_into("<I", info, 488, DATA_CLUSTERS - 2)
            struct.pack_into("<I", info, 492, 3)
            fh.seek(512)
            fh.write(bytes(info))
            fh.flush()
        with open(path, "rb") as fh:
            fs = FatFS(fh)
            entry = fs.find("knulli.device")
            assert entry is not None
            assert entry.name == "knulli.device"
            assert fs.read_file("knulli.device") == data
        assert fsck_ok(path)


def test_info_sector_stays_consistent_after_patch():
    with tempfile.TemporaryDirectory() as tmp:
        path = make_knulli_fat(os.path.join(tmp, "boot.vfat"))
        with open(path, "r+b") as fh:
            fs = FatFS(fh)
            total = fs.total_clusters
            fs.write_file("knulli.env", b"knulli_device=rg28xx\n")
            fh.flush()
            fh.seek(512)
            info = fh.read(512)
        used = sum(1 for c in range(2, total) if fs._fat_entry(c) != 0)
        assert info[0:4] == b"RRaA"
        assert info[484:488] == b"rrAa"
        # The stored free count excludes the two reserved FAT entries (clusters
        # 0 and 1); fsck.fat and knulli both use "data clusters - used".
        assert struct.unpack("<I", info[488:492])[0] == total - 2 - used
        assert struct.unpack("<I", info[492:496])[0] >= 2  # highest allocated cluster


def test_partition_size_caps_cluster_scan():
    """The knulli FAT metadata describes a larger logical volume than the
    physical partition; allocation must stay inside the partition."""
    with tempfile.TemporaryDirectory() as tmp:
        path = make_knulli_fat(os.path.join(tmp, "boot.vfat"))
        with open(path, "rb") as fh:
            logical = FatFS(fh).total_clusters
        with open(path, "rb") as fh:
            capped = FatFS(fh, base=0, size=16 * 1024 * 1024)
        assert capped.total_clusters < logical
        assert capped.total_clusters == (16 * 1024 * 1024 - 16384 * 512) // 4096 + 2


def test_knulli_ffff_padded_lfn_and_duplicate_entries():
    """Real knulli FATs pad the final LFN block with 0xFFFF (not 0x00) and can
    carry a duplicate short entry for knulli.env. The patcher must find the
    original entry (not create a third one), update it in place, and remove
    the duplicate so macOS and boot0 resolve the same file."""
    with tempfile.TemporaryDirectory() as tmp:
        path = make_knulli_fat(os.path.join(tmp, "boot.vfat"))
        old = b"knulli_device=rg40xx-v\n"
        short11 = b"KNULLI~1ENV"
        chk = lfn_checksum(short11)
        lfn = bytearray(32)
        lfn[0] = 0x41  # single chunk: order 1 with the 0x40 flag
        lfn[11] = 0x0F
        lfn[13] = chk
        chars = list("knulli.env") + ["\uffff"] * (13 - len("knulli.env"))
        for pos, ch in zip((1, 3, 5, 7, 9, 14, 16, 18, 20, 22, 24, 28, 30), chars):
            struct.pack_into("<H", lfn, pos, ord(ch))
        with open(path, "r+b") as fh:
            # root slot 0 holds the fixture's "KNULLI" volume label; the crafted
            # knulli-style entries (LFN, short, phantom duplicate) follow it.
            fh.seek(ROOT_SECTOR * 512 + 32)
            fh.write(bytes(lfn) + short_entry(short11, 0x20, 3, len(old)))
            fh.seek(ROOT_SECTOR * 512 + 96)
            fh.write(short_entry(b"KNULLI  ENV", 0x20, 0, 0))  # phantom dup
            fh.seek((ROOT_SECTOR + 8) * 512)  # cluster 3 data
            fh.write(old + b"\x00" * (4096 - len(old)))
            fh.seek(RESERVED * 512 + 3 * 4)
            fh.write(struct.pack("<I", 0x0FFFFFFF))
            fh.flush()
        with open(path, "r+b") as fh:
            fs = FatFS(fh)
            fs.write_file("knulli.env", b"knulli_device=rg35xx-plus\n")
            fh.flush()
            env_entries = [e for e in fs.dir_entries(fs.root_cluster)
                           if "env" in e.name.lower()]
            assert [e.name for e in env_entries] == ["knulli.env"]
            assert fs.read_file("knulli.env") == b"knulli_device=rg35xx-plus\n"
            # the phantom entry is marked deleted, not left dangling
            fh.seek(ROOT_SECTOR * 512 + 96)
            assert fh.read(1) == b"\xe5"
        assert fsck_ok(path)


def _root_raw_entries(fh, count=32):
    fh.seek(ROOT_SECTOR * 512)
    data = fh.read(count * 32)
    return [data[i:i + 32] for i in range(0, len(data), 32)]


def _lfn_codes(entry):
    return [struct.unpack_from("<H", entry, o)[0]
            for o in (1, 3, 5, 7, 9, 14, 16, 18, 20, 22, 24, 28, 30)]


def test_created_long_name_is_terminated_and_ffff_padded():
    """VFAT: a long name shorter than its 13-character block ends with one
    0x0000 and the rest is 0xFFFF. Windows ignores a zero-padded long name and
    shows the 8.3 name instead - which is how a pinned card ended up with
    `KNULLI.ENV` instead of `knulli.env`."""
    with tempfile.TemporaryDirectory() as tmp:
        path = make_knulli_fat(os.path.join(tmp, "boot.vfat"))
        with open(path, "r+b") as fh:
            fs = FatFS(fh)
            fs.write_file("knulli.env", b"knulli_device=rg40xx-v\n")
            fh.flush()
            entries = _root_raw_entries(fh)
        lfn = next(e for e in entries if e[11] == 0x0F)
        assert lfn[0] == 0x41
        codes = _lfn_codes(lfn)
        assert "".join(map(chr, codes[:10])) == "knulli.env"
        assert codes[10] == 0x0000
        assert codes[11:] == [0xFFFF, 0xFFFF]
        assert fsck_ok(path)


def test_created_files_have_archive_attribute_and_timestamps():
    with tempfile.TemporaryDirectory() as tmp:
        path = make_knulli_fat(os.path.join(tmp, "boot.vfat"))
        with open(path, "r+b") as fh:
            fs = FatFS(fh)
            fs.write_file("knulli.device", b"rg-cubexx\n")
            fh.flush()
            entry = fs.find("knulli.device")
            fh.seek(entry.offset)
            short = fh.read(32)
        assert short[11] == 0x20
        mtime, mdate = struct.unpack_from("<HH", short, 22)
        year = 1980 + (mdate >> 9)
        month = (mdate >> 5) & 0x0F
        assert year >= 2024 and 1 <= month <= 12
        assert struct.unpack_from("<H", short, 16)[0] == mdate  # created == modified


def test_removed_entries_are_marked_e5_including_their_long_name():
    """Byte 0 of an LFN entry is its sequence number: writing 0x05 there (the
    old behaviour) leaves a live orphan fragment that Windows/Linux still see."""
    with tempfile.TemporaryDirectory() as tmp:
        path = make_knulli_fat(os.path.join(tmp, "boot.vfat"))
        with open(path, "r+b") as fh:
            fs = FatFS(fh)
            fs.write_file("knulli.device", b"rg-cubexx\n")
            entry = fs.find("knulli.device")
            assert entry.lfn_offsets
            fs._remove_entry(entry)
            fh.flush()
            for off in list(entry.lfn_offsets) + [entry.offset]:
                fh.seek(off)
                assert fh.read(1) == b"\xe5"
            assert fs.find("knulli.device") is None
        assert fsck_ok(path)


def test_orphan_long_name_fragments_do_not_leak_into_the_next_name():
    with tempfile.TemporaryDirectory() as tmp:
        path = make_knulli_fat(os.path.join(tmp, "boot.vfat"))
        with open(path, "r+b") as fh:
            fs = FatFS(fh)
            fs.write_file("knulli.env", b"x\n")
            fh.flush()
            entries = _root_raw_entries(fh)
            idx = next(i for i, e in enumerate(entries) if e[11] == 0x0F)
            # an orphaned fragment (sequence 5, wrong checksum) right before the chain
            orphan = bytearray(entries[idx])
            orphan[0] = 0x05
            orphan[13] ^= 0x55
            fh.seek(ROOT_SECTOR * 512 + (idx + 2) * 32)
            tail = fh.read(64)
            fh.seek(ROOT_SECTOR * 512 + idx * 32)
            fh.write(bytes(orphan) + entries[idx] + entries[idx + 1] + tail)
            fh.flush()
            names = [e.name for e in FatFS(fh).dir_entries(fs.root_cluster)]
        assert "knulli.env" in names


def test_read_file_returns_exactly_the_file_size():
    with tempfile.TemporaryDirectory() as tmp:
        path = make_knulli_fat(os.path.join(tmp, "boot.vfat"))
        payload = bytes(range(256)) * 50  # spans several clusters
        with open(path, "r+b") as fh:
            fs = FatFS(fh)
            fs.write_file("big.bin", payload)
            assert fs.read_file("big.bin") == payload
