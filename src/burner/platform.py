"""Platform detection, in one place.

Every OS-specific branch goes through these three functions instead of reading
`sys.platform` / `os.name` inline. That has two benefits: the decision is made
in one spot (so a new platform only needs one change), and the Windows-only
code paths - PowerShell enumeration, UAC elevation, sector-aligned raw handles -
can be exercised on Linux and macOS by patching `is_windows` and feeding the
same code canned input.
"""

from __future__ import annotations

import os
import sys


def is_windows():
    """Running on Windows (the only platform where block devices are
    `\\\\.\\PhysicalDriveN` handles that need sector-aligned writes)."""
    return os.name == "nt"


def is_macos():
    return sys.platform == "darwin"


def is_linux():
    return sys.platform.startswith("linux")
