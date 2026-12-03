"""Raw chunked writer with per-chunk hashing (for verification)."""

from __future__ import annotations

import hashlib
import os
import time

CHUNK = 8 * 1024 * 1024  # 8 MiB


def flash(source, target, chunk=CHUNK, progress=None):
    """Write `source` to `target` (both file-like binary streams).

    Returns (bytes_written, list of (offset, length, sha256) chunk records).
    """
    records = []
    offset = 0
    while True:
        data = source.read(chunk)
        if not data:
            break
        target.write(data)
        records.append((offset, len(data), hashlib.sha256(data).hexdigest()))
        offset += len(data)
        if progress:
            progress(offset, len(data))
    target.flush()
    try:
        os.fsync(target.fileno())
    except (OSError, AttributeError):
        pass
    return offset, records


def verify(target, records, progress=None, retries=2):
    """Read back the target and compare chunk hashes.

    SD card readers sometimes return stale bytes immediately after large
    sequential writes, so mismatched chunks are re-read a couple of times
    before being reported. Returns a list of (offset, length, digest) for
    chunks that genuinely failed.
    """
    failures = []
    total = sum(length for _offset, length, _digest in records)
    done = 0
    for offset, length, digest in records:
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


def repair(source, target, records, failures, progress=None):
    """Rewrite the mismatched chunks from `source` and re-verify them.

    Returns the remaining failures (empty when the card is healthy).
    """
    wanted = [r for r in records if r[0] in {f[0] for f in failures}]
    for offset, length, _digest in wanted:
        source.seek(offset)
        target.seek(offset)
        target.write(source.read(length))
    target.flush()
    try:
        os.fsync(target.fileno())
    except (OSError, AttributeError):
        pass
    return verify(target, wanted)
