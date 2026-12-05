"""Raw chunked writer with per-chunk hashing (for verification)."""

from __future__ import annotations

import hashlib
import os
import time

CHUNK = 8 * 1024 * 1024  # 8 MiB


def flash(source, target, chunk=CHUNK, progress=None, should_cancel=None,
          recovery=None, retries=3, pre_flush=None):
    """Write `source` to `target` (both file-like binary streams).

    Returns (bytes_written, list of (offset, length, sha256) chunk records).
    `should_cancel` is polled before every chunk: the GUI's Cancel button sets a
    sentinel file rather than sending a signal, because Ctrl-C cannot be
    delivered to a process on Windows.

    `recovery` is an optional callable `(exception, offset)` tried when a write
    is refused. On Windows the mount manager can bring a volume of the card back
    online half way through, and every chunk that overlaps it then comes back as
    ERROR_ACCESS_DENIED (`[Errno 9] Bad file descriptor` through CPython) - the
    write would stop dead at the partition boundary. Re-locking the volumes and
    retrying the chunk is what makes such a flash finish.

    `pre_flush` is called after the last chunk but before flush()/fsync(): on a
    big image that tail can take tens of seconds, and callers use it to announce
    the phase so progress UIs do not sit at 100% while the card drains.
    """
    records = []
    offset = 0
    while True:
        if should_cancel and should_cancel():
            break
        data = source.read(chunk)
        if not data:
            break
        for attempt in range(retries + 1):
            try:
                target.seek(offset)
                target.write(data)
                break
            except OSError as exc:
                if attempt < retries and recovery and recovery(exc, offset):
                    continue
                raise OSError(
                    f"write at offset {offset} ({len(data)} bytes) failed: {exc}")
        records.append((offset, len(data), hashlib.sha256(data).hexdigest()))
        offset += len(data)
        if progress:
            progress(offset, len(data))
    if pre_flush:
        pre_flush()
    target.flush()
    try:
        os.fsync(target.fileno())
    except (OSError, AttributeError):
        pass
    return offset, records


def verify(target, records, progress=None, retries=2, should_cancel=None):
    """Read back the target and compare chunk hashes.

    SD card readers sometimes return stale bytes immediately after large
    sequential writes, so mismatched chunks are re-read a couple of times
    before being reported. Returns a list of (offset, length, digest) for
    chunks that genuinely failed. `should_cancel` stops the read-back pass
    early (the flash itself is already complete).
    """
    failures = []
    total = sum(length for _offset, length, _digest in records)
    done = 0
    for offset, length, digest in records:
        if should_cancel and should_cancel():
            break
        ok = False
        for _attempt in range(retries + 1):
            target.seek(offset)
            data = target.read(length)
            if hashlib.sha256(data).hexdigest() == digest:
                ok = True
                break
            time.sleep(0.25)
        if not ok:
            failures.append((offset, length, digest))
        done += length
        if progress:
            progress(done, total)
    return failures


def repair(source, target, records, failures, progress=None, recovery=None,
           retries=3):
    """Rewrite the mismatched chunks from `source` and re-verify them.

    Returns the remaining failures (empty when the card is healthy). `recovery`
    works exactly as in `flash()`: on Windows the OS re-mounts the freshly valid
    FAT volume, and rewriting a chunk inside it is refused until the volume is
    locked again.
    """
    wanted = [r for r in records if r[0] in {f[0] for f in failures}]
    for offset, length, _digest in wanted:
        for attempt in range(retries + 1):
            try:
                source.seek(offset)
                target.seek(offset)
                target.write(source.read(length))
                break
            except OSError as exc:
                if attempt < retries and recovery and recovery(exc, offset):
                    continue
                raise
    target.flush()
    try:
        os.fsync(target.fileno())
    except (OSError, AttributeError):
        pass
    return verify(target, wanted)
