"""Minimal FAT32 (VFAT) reader/writer over a raw partition stream.

Operates directly on the bytes of a FAT32 partition (no mounting), which is
what requirement 10 of the burner needs: the boot partition is patched at the
byte level after the raw flash.

Only the operations the burner needs are implemented: read a file, create or
overwrite a file (with VFAT long-name support), and rewrite the FAT copies on
commit.
"""

from __future__ import annotations

import struct
import time

FAT32_MARKER = 0x0FFFFFF8
FREE = 0x00000000
FAT_SIZE_16 = 0x0FFFFFFF


class FatError(Exception):
    pass


class DirEntry:
    """A parsed directory entry (short name + optional long name)."""

    def __init__(self, offset, sfn, lfn, attr, cluster, size, lfn_offsets=()):
        self.offset = offset      # byte offset of the 32-byte entry in the stream
        self.sfn = sfn            # 8.3 name, lower case
        self.lfn = lfn            # long name as stored (or None)
        self.attr = attr
        self.cluster = cluster
        self.size = size
        self.lfn_offsets = lfn_offsets  # offsets of the preceding LFN entries

    @property
    def name(self):
        return self.lfn if self.lfn else self.sfn

    def is_file(self):
        return not (self.attr & 0x10)


def _sfn_upper(name):
    return name.upper()


def lfn_checksum(sfn):
    """Checksum of an 11-byte short name, per the VFAT/Linux kernel algorithm
    (rotate-right then add each character). Matches what mtools/genimage write
    in the knulli images, so patched files stay kernel-compatible."""
    s = sfn[0] if isinstance(sfn[0], int) else ord(sfn[0])
    for ch in sfn[1:11]:
        code = ch if isinstance(ch, int) else ord(ch)
        s = ((s << 7) + (s >> 1) + code) & 0xFF
    return s


class FatFS:
    """FAT32 filesystem living inside `stream` starting at byte `base`."""

    def __init__(self, stream, base=0, size=None):
        self.stream = stream
        self.base = base
        self.byts_per_sec = 512  # real value parsed from the boot sector below
        boot = self._read_sector(0)
        if boot[510:512] != b"\x55\xAA":
            raise FatError("not a FAT boot sector")
        self.byts_per_sec = struct.unpack_from("<H", boot, 11)[0]
        self.sec_per_clus = boot[13]
        if self.sec_per_clus == 0:
            raise FatError("zero sectors per cluster")
        self.reserved = struct.unpack_from("<H", boot, 14)[0]
        self.num_fats = boot[16]
        self.total_sectors = struct.unpack_from("<I", boot, 32)[0]
        self.fat_size = struct.unpack_from("<I", boot, 36)[0]
        if self.fat_size == 0:
            raise FatError("FAT12/16 partitions are not supported")
        self.root_cluster = struct.unpack_from("<I", boot, 44)[0]
        self.cluster_size = self.byts_per_sec * self.sec_per_clus
        data_start = self.reserved + self.num_fats * self.fat_size
        self.total_clusters = (self.total_sectors - data_start) // self.sec_per_clus + 2
        # knulli boot FATs declare a logical volume larger than the actual
        # partition (the FAT metadata is authored for the whole universal card).
        # Clusters beyond the physical partition belong to other partitions:
        # allocating one there would silently overwrite the rootfs/storage area.
        if size is not None:
            physical = (size - data_start * self.byts_per_sec) // self.cluster_size + 2
            self.total_clusters = min(self.total_clusters, physical)

        # Load the whole FAT into memory; commit() writes it back to every copy.
        fat_bytes = self.num_fats * self.fat_size * self.byts_per_sec
        self.stream.seek(self.base + self.reserved * self.byts_per_sec)
        fat = self.stream.read(fat_bytes)
        if len(fat) != fat_bytes:
            raise FatError("truncated FAT table")
        self.fat = bytearray(fat[: self.fat_size * self.byts_per_sec])

    # ---------------------------------------------------------------- sectors
    def _read_sector(self, idx):
        self.stream.seek(self.base + idx * self.byts_per_sec)
        return self.stream.read(self.byts_per_sec)

    def _write_sector(self, idx, data):
        self.stream.seek(self.base + idx * self.byts_per_sec)
        self.stream.write(data)

    # ------------------------------------------------------------ FAT handling
    def _fat_entry(self, cluster):
        off = cluster * 4
        return struct.unpack_from("<I", self.fat, off)[0]

    def _set_fat_entry(self, cluster, value):
        struct.pack_into("<I", self.fat, cluster * 4, value)

    def cluster_chain(self, cluster):
        if cluster < 2:
            return []  # clusters 0 and 1 are reserved; never a data chain
        chain = []
        while cluster < FAT32_MARKER and len(chain) <= self.total_clusters:
            chain.append(cluster)
            cluster = self._fat_entry(cluster)
        return chain

    def _cluster_to_sector(self, cluster):
        data_start = self.reserved + self.num_fats * self.fat_size
        return data_start + (cluster - 2) * self.sec_per_clus

    def read_cluster(self, cluster):
        start = self.base + self._cluster_to_sector(cluster) * self.byts_per_sec
        self.stream.seek(start)
        return self.stream.read(self.cluster_size)

    def write_cluster(self, cluster, data):
        start = self.base + self._cluster_to_sector(cluster) * self.byts_per_sec
        self.stream.seek(start)
        self.stream.write(data)

    def free_clusters(self, count):
        clusters = []
        for c in range(2, self.total_clusters):
            if self._fat_entry(c) == FREE:
                clusters.append(c)
                if len(clusters) == count:
                    return clusters
        raise FatError("no free clusters on the boot partition")

    def commit(self):
        for i in range(self.num_fats):
            start = self.base + (self.reserved + i * self.fat_size) * self.byts_per_sec
            self.stream.seek(start)
            self.stream.write(bytes(self.fat))
        self.stream.flush()

    # ------------------------------------------------------------- directories
    def dir_entries(self, dir_cluster):
        """Yield DirEntry objects for a directory (LFN-aware)."""
        lfn_chars = []
        lfn_chk = None
        lfn_offsets = []
        for cluster in self.cluster_chain(dir_cluster):
            sector_data = self.read_cluster(cluster)
            for i in range(0, self.cluster_size, 32):
                entry = sector_data[i:i + 32]
                if entry[0] == 0x00:
                    break  # end of directory
                if entry[0] == 0xE5:
                    # Deleted entry (short or LFN). It also breaks any LFN chain
                    # in progress.
                    lfn_chars, lfn_chk, lfn_offsets = [], None, []
                    continue
                offset = self.base + self._cluster_to_sector(cluster) * self.byts_per_sec + i
                attr = entry[11]
                if attr == 0x0F:  # VFAT LFN entry
                    if entry[0] & 0x40:
                        # First (last-in-name) entry of a new chain: drop any
                        # orphaned fragments collected before it.
                        lfn_chars, lfn_offsets = [], []
                    elif lfn_chk is not None and entry[13] != lfn_chk:
                        lfn_chars, lfn_offsets = [], []
                    lfn_chk = entry[13]
                    chars = []
                    for o in (1, 3, 5, 7, 9, 14, 16, 18, 20, 22, 24, 28, 30):
                        chars.append(struct.unpack_from("<H", entry, o)[0])
                    # Entries appear before the short entry, in reverse block order.
                    lfn_chars = chars + lfn_chars
                    lfn_offsets.append(offset)
                    continue
                if attr == 0x12:
                    continue  # reserved entries (dot-dot etc.)
                raw_name = bytearray(entry[0:11])
                if raw_name[0] == 0x05:
                    raw_name[0] = 0xE5  # 0x05 escapes a name starting with 0xE5
                base = raw_name[0:8].decode("latin-1").rstrip().lower()
                ext = raw_name[8:11].decode("latin-1").rstrip().lower()
                sfn = base + ("." + ext if ext else "")
                lfn = None
                if lfn_chars:
                    # The name ends at the first 0x0000; the rest of the last
                    # block is 0xFFFF padding.
                    codes = lfn_chars[:lfn_chars.index(0)] if 0 in lfn_chars else lfn_chars
                    joined = "".join(chr(c) for c in codes if c != 0xFFFF)
                    if lfn_chk is None or lfn_checksum(bytes(entry[0:11])) == lfn_chk:
                        lfn = joined
                hi = struct.unpack_from("<H", entry, 20)[0]
                lo = struct.unpack_from("<H", entry, 26)[0]
                size = struct.unpack_from("<I", entry, 28)[0]
                yield DirEntry(offset, sfn, lfn, attr, (hi << 16) | lo, size,
                               tuple(lfn_offsets))
                lfn_chars = []
                lfn_chk = None
                lfn_offsets = []

    def find(self, path):
        """Return DirEntry for `path` (slash separated) or None."""
        cluster = self.root_cluster
        entry = None
        for part in [p for p in path.split("/") if p]:
            entry = None
            for e in self.dir_entries(cluster):
                if e.name.lower() == part.lower() or e.sfn.lower() == part.lower():
                    entry = e
                    break
            if entry is None:
                return None
            cluster = entry.cluster
        return entry

    # ---------------------------------------------------------------- files
    def read_file(self, path):
        entry = self.find(path)
        if entry is None or not entry.is_file():
            raise FatError(f"file not found: {path}")
        parts = []
        remaining = entry.size
        for cluster in self.cluster_chain(entry.cluster):
            if remaining <= 0:
                break
            parts.append(self.read_cluster(cluster)[:remaining])
            remaining -= self.cluster_size
        return b"".join(parts)

    def _make_sfn(self, parent_cluster, name):
        base = name.split(".")[0][:8] or "FILE"
        ext = name.split(".")[1][:3] if "." in name else ""
        candidate = f"{base}.{ext}" if ext else base
        existing = {e.sfn for e in self.dir_entries(parent_cluster)}
        if candidate.lower() in existing:
            for i in range(1, 1000):
                tail = f"~{i}"
                b = (base[: 8 - len(tail)] + tail).rstrip(".").upper()
                cand = f"{b}.{ext}" if ext else b
                if cand.lower() not in existing:
                    return cand.upper()
            raise FatError("too many name collisions in directory")
        return candidate.upper()

    def write_file(self, path, data):
        parts = [p for p in path.split("/") if p]
        if not parts:
            raise FatError("empty path")
        # Walk to parent, creating directories as needed.
        parent_cluster = self.root_cluster
        parent_entry = None
        for part in parts[:-1]:
            entry = None
            for e in self.dir_entries(parent_cluster):
                if (e.name.lower() == part.lower() or e.sfn.lower() == part.lower()) \
                        and e.attr & 0x10:
                    entry = e
                    break
            if entry is None:
                entry = self._create_entry(parent_cluster, part, is_dir=True)
            parent_cluster = entry.cluster
        name = parts[-1]
        targets = [e for e in self.dir_entries(parent_cluster)
                   if e.name.lower() == name.lower() or e.sfn.lower() == name.lower()]
        if targets:
            self._update_file(parent_cluster, targets[0], data)
            # knulli FATs can contain duplicate entries for the same long name
            # (e.g. KNULLI.ENV alongside KNULLI~1.ENV): macOS resolves the first,
            # boot0 may resolve either. Update the first and delete the extras so
            # every reader sees the same file.
            for dup in targets[1:]:
                self._remove_entry(dup)
        else:
            entry = self._create_entry(parent_cluster, name, is_dir=False)
            self._update_file(parent_cluster, entry, data)
        self._update_free_count()

    def _remove_entry(self, entry):
        """Mark a short entry and its LFN chain as deleted and free its clusters."""
        # 0xE5 is the "deleted" marker for LFN entries too. (Byte 0 of an LFN
        # entry is its sequence number, so anything else - e.g. 0x05 - leaves
        # a live, orphaned long-name fragment behind.)
        for off in entry.lfn_offsets:
            self.stream.seek(off)
            self.stream.write(b"\xe5")
        self.stream.seek(entry.offset)
        self.stream.write(b"\xe5")
        for c in self.cluster_chain(entry.cluster):
            self._set_fat_entry(c, FREE)
        self.commit()
        # The clusters of a deleted file are free space now; leaving the info
        # sector count stale makes fsck.fat report "Free cluster summary wrong".
        self._update_free_count()

    def _update_free_count(self):
        """Recompute the cluster bookkeeping in the FAT32 info sector (the
        'RRaA' structure referenced by boot sector offset 48). FAT32 keeps
        this count in the info sector, *not* in the boot sector, and we must
        not touch any other boot-sector bytes: the knulli images' boot code
        and BPB layout are authored by the knulli build and must be preserved
        exactly.

        knulli (dosfstools) layout: rrAa magic @484, free clusters @488,
        highest allocated cluster @492. The free count is
        "data clusters - allocated clusters": fsck.fat and the knulli build
        both count the two reserved FAT entries (clusters 0 and 1) as used,
        so writing "total clusters - used" would be 2 too high and fsck.fat
        reports "Free cluster summary wrong". Verified byte-exact against real
        knulli boot FATs (both fsck_msdos and fsck.vfat agree on the result).
        """
        boot = self._read_sector(0)
        info_sector = struct.unpack_from("<H", boot, 48)[0]
        if not info_sector:
            return
        sec = bytearray(self._read_sector(info_sector))
        if sec[0:4] != b"RRaA":
            return  # not a real info sector; leave the image alone
        used = 0
        highest = 0
        for c in range(2, self.total_clusters):
            if self._fat_entry(c) != FREE:
                used += 1
                highest = c
        # self.total_clusters counts the two reserved FAT entries; the free
        # count stored in the info sector does not.
        free = self.total_clusters - 2 - used
        sec[488:492] = struct.pack("<I", free)
        if highest and sec[484:488] == b"rrAa":
            sec[492:496] = struct.pack("<I", highest)
        self._write_sector(info_sector, bytes(sec))

    def _dir_free_slot(self, dir_cluster, nbytes=32):
        """Byte offset of `nbytes` of consecutive free directory slots.

        New entries go at the end-of-directory marker. The run must not cross a
        cluster boundary: the directory's clusters need not be contiguous on
        disk. When the tail of the last cluster is too small, it is filled with
        deleted (0xE5) entries - so readers keep scanning instead of stopping
        at a 0x00 marker - and the directory is extended by a fresh cluster.
        """
        chain = self.cluster_chain(dir_cluster)
        for cluster in chain:
            sector_data = self.read_cluster(cluster)
            base = self.base + self._cluster_to_sector(cluster) * self.byts_per_sec
            for i in range(0, self.cluster_size, 32):
                if sector_data[i] == 0x00:
                    if i + nbytes <= self.cluster_size:
                        return base + i
                    filler = bytearray(self.cluster_size - i)
                    for j in range(0, len(filler), 32):
                        filler[j] = 0xE5
                    self.stream.seek(base + i)
                    self.stream.write(bytes(filler))
                    break
        new = self.free_clusters(1)[0]
        self._set_fat_entry(chain[-1], new)
        self._set_fat_entry(new, FAT_SIZE_16)
        self.write_cluster(new, bytes(self.cluster_size))
        return self.base + self._cluster_to_sector(new) * self.byts_per_sec

    @staticmethod
    def _fat_timestamp(now=None):
        """(time, date) words in FAT format for the local time."""
        t = time.localtime(now)
        fat_time = (t.tm_hour << 11) | (t.tm_min << 5) | (t.tm_sec // 2)
        fat_date = (max(t.tm_year - 1980, 0) << 9) | (t.tm_mon << 5) | t.tm_mday
        return fat_time, fat_date

    def _create_entry(self, parent_cluster, name, is_dir):
        sfn_name = self._make_sfn(parent_cluster, name)
        needs_lfn = name.lower() != sfn_name.lower() or len(name) > 8
        nbytes = 32 * (1 + ((len(name) + 12) // 13 if needs_lfn else 0))
        slot = self._dir_free_slot(parent_cluster, nbytes)
        sfn = sfn_name
        sfn_bytes = bytearray(11)
        if "." in sfn:
            base, ext = sfn.split(".", 1)
        else:
            base, ext = sfn, ""
        sfn_bytes[0:8] = base.ljust(8).encode("ascii")
        sfn_bytes[8:11] = ext.ljust(3).encode("ascii")
        sfn_bytes = bytes(sfn_bytes)
        entries = []
        # Always attach an LFN entry for names we write (they are all lowercase
        # long names such as knulli.device / extlinux.conf).
        if needs_lfn:
            chk = lfn_checksum(sfn_bytes)
            n = len(name)
            blocks = (n + 12) // 13
            for k in range(blocks - 1, -1, -1):
                entry = bytearray(32)
                # Entries are written with descending sequence numbers and the
                # first one (highest sequence, the tail of the name) carries the
                # 0x40 flag -- exactly what dosfstools/knulli write.
                entry[0] = (k + 1) | (0x40 if k == blocks - 1 else 0)
                entry[11] = 0x0F  # VFAT LFN attribute
                entry[13] = chk
                # A name that does not fill its last 13-character block ends
                # with one 0x0000 and is padded with 0xFFFF (VFAT spec). Windows
                # rejects a long name padded with zeros and falls back to the
                # 8.3 name - that is how knulli.env became KNULLI.ENV.
                codes = [ord(ch) for ch in name[k * 13:(k + 1) * 13]]
                if len(codes) < 13:
                    codes.append(0x0000)
                codes += [0xFFFF] * (13 - len(codes))
                positions = [1, 3, 5, 7, 9, 14, 16, 18, 20, 22, 24, 28, 30]
                for pos, code in zip(positions, codes):
                    struct.pack_into("<H", entry, pos, code)
                entries.append(bytes(entry))
        entries.append(sfn_bytes + bytearray(21))
        total = len(entries) * 32
        # Read the slot region and write entries into it.
        self.stream.seek(slot)
        region = self.stream.read(max(total, 32))
        blob = bytearray(region[: max(total, 32)])
        blob[0:total] = b"".join(entries)
        self.stream.seek(slot)
        self.stream.write(bytes(blob))
        first = 0
        if is_dir:
            first = self.free_clusters(1)[0]
            self._set_fat_entry(first, FAT_SIZE_16)
            # Initialize the new directory cluster with "." and ".." entries
            # in the mtools/kernel format: name is "."/".." padded with
            # spaces to 11 bytes; ".." points to 0 when the parent is root.
            dot = bytearray(32)
            dot[0:11] = b".          "
            dot[11] = 0x10
            dot[26:28] = struct.pack("<H", first & 0xFFFF)
            dot[20:22] = struct.pack("<H", (first >> 16) & 0xFFFF)
            parent_num = 0 if parent_cluster == self.root_cluster else parent_cluster
            dotdot = bytearray(32)
            dotdot[0:11] = b"..         "
            dotdot[11] = 0x10
            dotdot[26:28] = struct.pack("<H", parent_num & 0xFFFF)
            dotdot[20:22] = struct.pack("<H", (parent_num >> 16) & 0xFFFF)
            self.write_cluster(first, bytes(dot + dotdot) + b"\x00" * (self.cluster_size - 64))
        # 32-byte short entry fields: attr, first cluster, size.
        short_off = slot + (total - 32)
        entry32 = bytearray(32)
        entry32[0:11] = sfn_bytes
        entry32[11] = 0x10 if is_dir else 0x20  # directory / archive
        fat_time, fat_date = self._fat_timestamp()
        struct.pack_into("<HH", entry32, 14, fat_time, fat_date)  # created
        struct.pack_into("<H", entry32, 18, fat_date)              # accessed
        struct.pack_into("<HH", entry32, 22, fat_time, fat_date)  # modified
        entry32[20:22] = struct.pack("<H", (first >> 16) & 0xFFFF)
        entry32[26:28] = struct.pack("<H", first & 0xFFFF)
        entry32[28:32] = struct.pack("<I", 0)
        self.stream.seek(short_off)
        self.stream.write(bytes(entry32))
        return DirEntry(short_off, sfn.lower(), name, 0x10 if is_dir else 0x20, first, 0)

    def _update_file(self, parent_cluster, entry, data):
        need = max(1, (len(data) + self.cluster_size - 1) // self.cluster_size)
        chain = self.cluster_chain(entry.cluster) if entry.cluster else []
        if len(chain) < need:
            extra = self.free_clusters(need - len(chain))
            if chain:
                self._set_fat_entry(chain[-1], extra[0])
            chain.extend(extra)
            for i, c in enumerate(chain):
                self._set_fat_entry(c, chain[i + 1] if i + 1 < len(chain) else FAT_SIZE_16)
        written = 0
        for i, c in enumerate(chain[: need]):
            chunk = data[written:written + self.cluster_size]
            chunk = chunk.ljust(self.cluster_size, b"\x00")
            self.write_cluster(c, chunk)
            written += self.cluster_size
        # Refresh size and first cluster in the short entry.
        self.stream.seek(entry.offset)
        short = self.stream.read(32)
        short = bytearray(short)
        short[20:22] = struct.pack("<H", (chain[0] >> 16) & 0xFFFF)
        short[26:28] = struct.pack("<H", chain[0] & 0xFFFF)
        short[28:32] = struct.pack("<I", len(data))
        self.stream.seek(entry.offset)
        self.stream.write(bytes(short))
        self.commit()
