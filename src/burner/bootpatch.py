"""Patch the boot FAT partition of a flashed knulli card to pin a board.

A universal knulli card pins a specific H700 board with three files on the
boot partition (verified against a real knulli card):
  knulli.device             -> "<slug>\n"
  extlinux/extlinux.conf   -> `default <slug>` line
  knulli.env               -> knulli_device=<slug> and knulli_logo=<bootlogo>

When no board is selected nothing is written: extlinux keeps
`default select`, and the device boots the chooser (knulli-devsel).

Device-specific images (e.g. the gladiator builds) ship without these files
and their boot FAT has no free clusters inside the partition: patching such
an image degrades gracefully (the files are skipped with a warning) rather
than corrupting neighbouring partitions.
"""

from __future__ import annotations

import re

from .fatfs import FatError, FatFS
from .gpt import find_boot_fat
from .models import logo_for


def _write_pin_file(fs, path, data, warnings):
    try:
        fs.write_file(path, data)
        return True
    except FatError as exc:
        warnings.append(f"could not write {path}: {exc}")
        return False


def patch_boot_partition(stream, model_slug, base=None, size=None):
    """Pin `model_slug` on the flashed target.

    `base`/`size` describe the FAT partition when it is already known (e.g.
    a standalone boot-FAT image); otherwise the boot partition is located
    through the GPT of the flashed target.
    """
    if base is not None or size is not None:
        boot = {"name": "boot", "offset": base or 0, "size": size or 0}
    else:
        boot = find_boot_fat(stream)
    fs = FatFS(stream, base=boot["offset"], size=boot["size"] or None)
    warnings = []

    # knulli.device: read current value and rewrite.
    current = ""
    entry = fs.find("knulli.device")
    if entry:
        current = fs.read_file("knulli.device").decode("utf-8").strip()
    _write_pin_file(fs, "knulli.device", f"{model_slug}\n".encode(), warnings)

    # knulli.env: the lines U-Boot and the boot script expect.
    logo = logo_for(model_slug)
    env = f"knulli_device={model_slug}\n"
    if logo:
        env += f"knulli_logo=bootlogo-{logo}.bmp\n"
    _write_pin_file(fs, "knulli.env", env.encode(), warnings)

    # extlinux/extlinux.conf: flip the default entry to the chosen board.
    entry = fs.find("extlinux/extlinux.conf")
    if entry:
        conf = fs.read_file("extlinux/extlinux.conf")
        if re.search(rb"^default ", conf, re.MULTILINE):
            conf = re.sub(rb"^default .*$", f"default {model_slug}".encode(),
                          conf, count=1, flags=re.MULTILINE)
            _write_pin_file(fs, "extlinux/extlinux.conf", conf, warnings)
        else:
            warnings.append("extlinux.conf has no 'default' line; left untouched")
    else:
        warnings.append("no extlinux/extlinux.conf on this image (device-specific "
                        "build?); extlinux default not patched")

    # boot/knulli.board is updated by boot0 from knulli.device; mirror it if present.
    if fs.find("boot/knulli.board"):
        _write_pin_file(fs, "boot/knulli.board", f"{model_slug}\n".encode(), warnings)

    return {
        "boot_partition": boot,
        "previous_device": current,
        "model": model_slug,
        "warnings": warnings,
    }


def show_boot_partition_state(stream, base=None, size=None):
    """Read back knulli.device / knulli.env / extlinux default for display."""
    if base is not None or size is not None:
        boot = {"name": "boot", "offset": base or 0, "size": size or 0}
    else:
        boot = find_boot_fat(stream)
    fs = FatFS(stream, base=boot["offset"], size=boot["size"] or None)
    state = {"boot_partition": boot}
    for key, path in (("knulli.device", "knulli.device"), ("knulli.env", "knulli.env"),
                      ("extlinux_default", "extlinux/extlinux.conf")):
        try:
            data = fs.read_file(path).decode("utf-8", "replace")
        except Exception:
            data = ""
        if key == "extlinux_default":
            m = re.search(r"^default (.*)$", data, re.MULTILINE)
            state[key] = m.group(1) if m else "(none)"
        else:
            state[key] = data.strip()
    return state
