"""knulli-burner CLI (M0 spike).

Examples:
  knulli-burner devices
  knulli-burner flash --image knulli-h700-devel-....img.gz --target /dev/sdb \
      --model rg40xx-v
  knulli-burner flash --image knulli-h700-devel-....img.gz --target-file test.bin \
      --model rg28xx --countdown 0 --verify
"""

from __future__ import annotations

import argparse
import gzip
import os
import sys
import time
import urllib.request

from .bootpatch import patch_boot_partition, show_boot_partition_state, verify_boot_partition
from .devices import (
    MAX_DEFAULT_SIZE,
    blocked_windows_ranges,
    device_label,
    device_size,
    is_internal_device,
    list_devices,
    mounted_devices_for,
    raw_device_path,
    release_windows_volumes,
    unmount_device,
    unmount_windows_device,
)
from .elevate import (
    elevated_popen,
    is_root,
    iter_child_output,
    needs_elevation,
)
from .gpt import GptError, fit_gpt_to_disk, gpt_status, repair_gpt
from .images import (
    DEFAULT_CACHE_DIR,
    check_stream,
    classify_asset,
    download_image,
    list_release_images,
    local_images,
    open_image,
    release_type,
    sidecar_checksum,
    ssl_context,
)
from .models import CHIP_LABELS, DEVICE_CATALOG, H700_DEVICES, SELECT, chip_family, logo_for
from .platform import is_macos, is_windows
from .rawio import is_block_device, open_target_stream
from .writer import flash, repair, verify

MIN_CARD_BYTES = 16 * 1024 * 1024 * 1024  # requirement: minimum 16 GB card


class Cancelled(Exception):
    """Raised inside the flash pipeline when the GUI signals a cancel."""


def human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def elevated_already():
    """True when the process has the privileges the raw write needs."""
    return is_root() or bool(os.environ.get("KNULLI_BURNER_ELEVATED"))


def ensure_elevated(target, action):
    """Windows: a physical drive can only be opened by an administrator.

    Re-run this exact command once through the UAC prompt and stream the
    child's output back to this console. On Linux/macOS the caller uses sudo
    (or the write is to a plain file), so this does nothing.
    """
    if not needs_elevation(target) or elevated_already() or not is_windows():
        return
    print(f"{action} {target} needs administrator privileges; accept the "
          "Windows elevation prompt to continue.", flush=True)
    sys.exit(rerun_elevated())


def cmd_gui(args):
    argv = []
    for d in args.local_dir:
        argv += ["--local-dir", d]
    if args.selftest:
        argv.append("--selftest")
    if args.selftest_flash:
        argv += ["--selftest-flash", args.selftest_flash]
    if args.no_logo:
        argv.append("--no-logo")
    if args.theme:
        argv += ["--theme", args.theme]
    from .gui import main as gui_main

    sys.exit(gui_main(argv))


def cmd_unmount(args):
    ensure_elevated(args.device, "Dismounting")
    mounts = mounted_devices_for(args.device)
    unmounted = unmount_device(args.device)
    if is_windows() and is_block_device(args.device):
        # A drive letter is not proof of anything: what matters is that Windows
        # no longer blocks raw writes inside the card's partitions.
        blocked = blocked_windows_ranges(args.device)
        if blocked:
            ranges = ", ".join(f"{human(off)} .. {human(off + size)}"
                               for off, size in blocked)
            sys.exit(f"{args.device} is still write-blocked by Windows "
                     f"(volumes at {ranges}). A flash would stop at that partition "
                     "boundary; close whatever is using the card and retry.")
        print(f"{args.device}: raw writes allowed, volumes offline"
              + (f" ({', '.join(unmounted)})" if unmounted else ""))
        return
    if not mounts:
        print(f"{args.device} has no mounted partitions")
        return
    if not unmounted:
        sys.exit(f"could not unmount {args.device}")
    for mnt in unmounted:
        print(f"unmounted {mnt}")


def cmd_devices(args):
    devices = list_devices(show_all=args.all)
    if not devices:
        print("No candidate SD card / removable devices found.")
        return
    for d in devices:
        kind = d.get("kind") or ("removable" if d["removable"] else "fixed")
        print(f"{d['path']}: {device_label(d)}  {human(d['size'])}  {kind}")
    if not args.all:
        print("(external drives over 256 GB are hidden by default; "
              "rerun with --all to list them)")


def cmd_models(args):
    """List every catalog device grouped by board/chip; --board narrows it.

    rk3566 and rk3568 are one family (CHIP_FAMILIES), so either name lists
    the same devices.
    """
    board = (getattr(args, "board", None) or "").strip().lower()
    groups = {}  # chip -> [(slug, maker, model)], catalog order preserved
    for slug, maker, model, chip in DEVICE_CATALOG:
        if board and chip_family(chip) != chip_family(board):
            continue
        groups.setdefault(chip, []).append((slug, maker, model))
    if not groups:
        sys.exit(f"no models known for board '{board}'; run knulli-burner models "
                 "without --board to see every chip")
    print("Knulli models (board slugs pinned as knulli.device):")
    for chip, devs in groups.items():
        label = CHIP_LABELS.get(chip) or chip.upper()
        print(f"\n{label} [{chip}]")
        for slug, maker, model in devs:
            logo = logo_for(slug)
            suffix = f"  (logo {logo})" if logo else ""
            print(f"  {slug:20} {maker} {model}{suffix}")
        if chip == "h700":
            print(f"  {SELECT:20} generic card: onboard device switcher picks the board")


def resolve_image(spec, progress=None):
    """Resolve --image: a local path, a cached asset name, or a release URL.

    http(s) URLs (what the GUI release list carries) are downloaded to the
    cache dir first, with checksum verification when the release provides a
    .sha256 sidecar, then flashed from the cache.
    """
    if spec.startswith("http://") or spec.startswith("https://"):
        name = spec.rsplit("/", 1)[-1]
        dest = os.path.join(DEFAULT_CACHE_DIR, name)
        if os.path.exists(dest):
            print(f"Using cached image: {dest}", flush=True)
            return dest
        expected = None
        size_hint = None
        try:
            for a in list_release_images():
                if a["url"] == spec:
                    size_hint = a.get("size")
                    if a.get("sidecar"):
                        sc = a["sidecar"]
                        with urllib.request.urlopen(
                            sc["url"], timeout=15, context=ssl_context(),
                        ) as resp:
                            expected = (sc["algo"], resp.read().strip().split()[0])
                    break
        except Exception:
            pass  # checksum/size lookup is best-effort
        print(f"Downloading {name} -> {dest}", flush=True)
        try:
            dest, _ = download_image(
                spec, dest, expected=expected, size_hint=size_hint,
                progress=progress,
            )
        except Exception as exc:
            sys.exit(f"download failed: {exc}")
        return dest
    if os.path.exists(spec):
        return os.path.abspath(spec)
    # A path that does not resolve in *this* process' working directory: the GUI
    # and the elevated flash child do not share a cwd (Start-Process starts the
    # child in its own), so a relative local-dir path can look missing. Try it
    # absolutely, then fall back to matching the file name in the cache.
    absolute = os.path.abspath(spec)
    if os.path.exists(absolute):
        return absolute
    for img in local_images(DEFAULT_CACHE_DIR):
        if img["name"] == spec or img["name"] == os.path.basename(spec):
            return img["path"]
    sys.exit(f"image '{spec}' not found locally; download it first: "
            f"knulli-burner download --name {spec}")


def cmd_images(args):
    """List every known image (releases + local dirs), all boards by default.

    --board and --release-type narrow the list; a bare invocation shows
    everything, including non-H700 chips.
    """
    board = (getattr(args, "board", None) or "").strip().lower()
    rtype = (getattr(args, "release_type", None) or "").strip().lower()
    if rtype == "github":          # alias: public GitHub releases are stable
        rtype = "stable"

    rows = []

    def add(asset, source):
        name = asset["name"]
        chip = (asset.get("chip") or classify_asset(name)[0] or "").lower()
        kind = release_type(name, asset.get("relpath", ""))
        if board and chip != board:
            return
        if rtype and kind != rtype:
            return
        rows.append((name, chip, kind, asset.get("release") or "local",
                     asset["size"], asset["universal"], source))

    if args.local_dir:
        for img in local_images(args.local_dir):
            add(img, "local")
    try:
        releases = list_release_images()
    except OSError as exc:
        print(f"could not list releases ({exc}); using local images only",
              file=sys.stderr)
        releases = []
    for a in releases:
        if args.local_dir and a["name"] in {r[0] for r in rows}:
            continue
        add(a, "release")

    if not rows:
        print("No images found.")
        return
    for name, chip, kind, release, size, universal, source in rows:
        tag = "universal" if universal else "device-specific"
        print(f"{release:12} {name:52} {human(size):8} {tag:16} {kind:12} [{source}]")


def cmd_download(args):
    dest_dir = args.dest_dir or DEFAULT_CACHE_DIR
    asset = None
    if args.url:
        url, name, size, sidecar = args.url, os.path.basename(args.url), None, None
    else:
        if not args.name:
            sys.exit("give --name <asset> or --url <https...>")
        try:
            releases = list_release_images()
        except OSError as exc:
            sys.exit(f"could not list releases ({exc}); try again later "
                     "or pass --url directly")
        for a in releases:
            if a["name"] == args.name:
                asset = a
                break
        if not asset:
            sys.exit(f"no release asset named '{args.name}'; try knulli-burner images")
        url, name, size, sidecar = asset["url"], asset["name"], asset["size"], asset["sidecar"]
    dest = os.path.join(dest_dir, name)
    if os.path.exists(dest) and (not size or os.path.getsize(dest) == size):
        print(f"Already downloaded: {dest}")
        return
    expected = None
    if sidecar:
        print(f"Fetching {sidecar['algo']} sidecar ...")
        import urllib.request

        with urllib.request.urlopen(
            sidecar["url"], timeout=15, context=ssl_context(),
        ) as resp:
            expected = (sidecar["algo"], resp.read().strip().split()[0])

    def progress(done, total):
        if total:
            pct = 100.0 * done / total
            print(f"\r  {human(done)} / {human(total)} ({pct:.1f}%)", end="", flush=True)
        else:
            print(f"\r  {human(done)}", end="", flush=True)

    try:
        path, n = download_image(url, dest, expected=expected, size_hint=size, progress=progress)
    except Exception as exc:
        print(f"\nDownload failed: {exc}")
        sys.exit(1)
    print(f"\nSaved: {path} ({human(n)})")


def permission_hint(target, exc):
    """Explain the two ways a raw-device open can be refused.

    macOS gates block-device access behind Full Disk Access (TCC), even for
    root. Windows refuses `\\\\.\\PhysicalDriveN` outright for a standard user:
    the write has to run elevated.
    """
    if is_macos() and target.startswith("/dev/") and getattr(exc, "errno", 0) == 1:
        return ("\nmacOS privacy protection is blocking raw access to the card.\n"
                "  1. System Settings -> Privacy & Security -> Full Disk Access\n"
                "  2. Add the app running knulli-burner (Terminal, iTerm, or the app\n"
                "     you launched it from) and restart the app.\n"
                "  Running knulli-burner from Terminal.app usually works immediately.")
    if is_windows() and target.startswith("\\\\.\\") and getattr(exc, "winerror", 0) in (5, 1):
        return ("\nWindows refuses raw writes to a physical drive unless the process is\n"
               "  administrator. Run knulli-burner as administrator, or let the GUI\n"
               "  raise the UAC prompt when you press Flash.")
    return ""


def cancel_requested(cancel_file):
    """True once the GUI has written its cancel marker.

    A sentinel file is used instead of a signal because Ctrl-C cannot be
    delivered to a process on Windows (and the write runs in an elevated
    child that is not a child of the GUI at all).
    """
    if not cancel_file:
        return False
    try:
        with open(cancel_file, "r") as fh:
            return "cancel" in fh.read()
    except OSError:
        return False


def write_recovery(target):
    """A callable that re-locks the target's volumes when a raw write is refused.

    Windows brings a volume of the card back online as soon as it becomes a valid
    file system, and every chunk overlapping it then fails with
    ERROR_ACCESS_DENIED. Without this the flash stops dead at the first chunk
    that straddles the partition boundary. Returns None when recovery is not
    possible (not Windows, not a raw drive, or not elevated).
    """
    if not is_windows() or not is_block_device(target) or not elevated_already():
        return None

    def recover(exc, offset):
        # CPython reports ERROR_ACCESS_DENIED as errno 13 and
        # ERROR_INVALID_HANDLE as errno 9 ("Bad file descriptor"); both mean the
        # mount manager is holding the range we are trying to write.
        if getattr(exc, "winerror", None) not in (5, 6) and exc.errno not in (9, 13):
            return False
        print(f"Windows is holding a volume of {target} mid-flash; locking the "
              "volumes again and retrying this chunk ...", flush=True)
        released = unmount_windows_device(target)
        if released:
            print(f"  re-mounted volumes offline: {', '.join(released)}", flush=True)
        return True

    return recover


def open_target(target, retries=3):
    """Open the flash target for writing. Block devices must already exist;
    plain files (used for testing) are created if missing.

    macOS auto-mounts a card's FAT partition as soon as it becomes valid, and
    then a raw write open fails with EBUSY (errno 16) — this is what killed the
    mid-verify repair. When that happens, unmount again and retry.
    """
    for attempt in range(retries):
        try:
            if is_block_device(target):
                return open_target_stream(target, size=device_size(target))
            return open_target_stream(target)
        except FileNotFoundError:
            if is_block_device(target):
                raise
            return open(target, "wb")
        except PermissionError as exc:
            hint = permission_hint(target, exc)
            raise OSError(f"cannot open {target}: {exc}\n{hint}") from exc
        except OSError as exc:
            if exc.errno == 16 and attempt < retries - 1:
                print("target busy (the OS re-mounted the card); unmounting and "
                      "retrying ...", flush=True)
                if is_block_device(target):
                    ensure_unmounted(target.replace("rdisk", "disk"))
                time.sleep(1)
                continue
            raise


def ensure_unmounted(target):
    """Raw writes need the volumes offline: unmount the target automatically.

    On Linux/macOS this works unprivileged. On Windows dropping the drive letters
    is not enough: the OS denies raw writes to every sector inside a mounted
    volume, so each volume has to be locked and dismounted, which needs
    administrator rights. The unprivileged parent says so and the elevated child
    does the real work just before the write.
    """
    if not is_block_device(target):
        return
    if is_windows() and target.startswith("\\\\.\\"):
        if not elevated_already():
            print(f"{target}: the elevated write will lock and dismount its "
                  "volumes before flashing", flush=True)
            return
        released = unmount_device(target)
        if released:
            print(f"Unmounted {target}: {', '.join(released)}", flush=True)
        else:
            print(f"{target}: no volumes to dismount", flush=True)
        return
    if not mounted_devices_for(target):
        return
    unmounted = unmount_device(target)
    if mounted_devices_for(target):
        if is_windows() and not is_root():
            print(f"{target} is still mounted; the elevated write will dismount "
                  "it before flashing", flush=True)
            return
        sys.exit(f"{target} is mounted and could not be unmounted; close "
                 f"anything using it or run: knulli-burner unmount --device {target}")
    print(f"Unmounted {target}: {', '.join(unmounted)}", flush=True)


def cmd_patch(args):
    """Pin a board model on an already-flashed knulli card (no re-flash)."""
    target = args.device
    known = {slug for slug, _l, _c, _g in H700_DEVICES} | {SELECT}
    if args.model not in known:
        sys.exit(f"unknown model '{args.model}'; use knulli-burner models")
    if is_block_device(target) and is_windows() and is_internal_device(target):
        sys.exit(f"{target} is the machine's own or an internal disk; the burner "
                 "only writes SD/MMC/USB cards.")
    ensure_elevated(target, "Pinning")
    ensure_unmounted(target)
    raw = raw_device_path(target)
    try:
        with open_target(raw) as fh:
            result = patch_boot_partition(fh, args.model)
            state = show_boot_partition_state(fh)
            check = verify_boot_partition(fh)
    except OSError as exc:
        sys.exit(f"cannot open {target}: {exc}\n{permission_hint(target, exc)}")
    print(f"Pinned {target}: knulli.device={result['model']} "
          f"(was {result['previous_device'] or 'absent'})")
    for warning in result["warnings"]:
        print(f"  note: {warning}")
    print("Read-back state:")
    for key in ("knulli.device", "knulli.env", "extlinux_default"):
        print(f"  {key}: {state[key]}")
    print("Boot partition self-check: " + ("OK" if check["ok"] else "PROBLEM"))
    for problem in check["problems"]:
        print(f"  {problem}")
    for note in check["notes"]:
        print(f"  note: {note}")
    print("Done.")


def print_gpt_status(status, prefix="  "):
    primary = status["primary"]
    if primary.get("valid"):
        print(f"{prefix}primary GPT: OK (entry array at LBA {primary['entry_lba']}, "
              f"backup expected at LBA {primary['alt_lba']})")
    for problem in status["problems"]:
        print(f"{prefix}problem: {problem}")


def finalize_partition_table(target, write_target):
    """Make the image's GPT describe the whole card (what `sgdisk -e` does).

    A byte-exact copy of an image leaves its backup GPT in the middle of a
    bigger card. Windows treats that as damage and rewrites the primary header
    with an entry-array pointer into the boot package; the handheld then stops
    after the U-Boot splash. Moving the backup to the end of the card, with the
    same partitions and the primary array where the image put it, leaves
    nothing to "repair". Returns True when the table is valid afterwards.
    """
    size = device_size(target)
    if not size:
        print(f"WARNING: size of {target} unknown; the partition table was left "
              "as in the image", flush=True)
        return False
    try:
        with open_target(write_target) as dst:
            result = fit_gpt_to_disk(dst, size)
            status = gpt_status(dst, size)
    except GptError as exc:
        print(f"WARNING: partition table not adjusted: {exc}", flush=True)
        return False
    if result["changed"] and result["old_alt_lba"] != result["alt_lba"]:
        print(f"Partition table fitted to the card: backup GPT moved from LBA "
              f"{result['old_alt_lba']} to LBA {result['alt_lba']} (partitions and "
              "bootloader area unchanged)", flush=True)
    elif result["mbr_changed"]:
        print("Partition table fitted to the card: protective MBR resized", flush=True)
    print("Partition table check: " + ("OK" if status["ok"] else "PROBLEM"), flush=True)
    print_gpt_status(status)
    return status["ok"]


def check_partition_table_after_release(target, write_target, repair_allowed=True,
                                        settle=5.0):
    """Windows: hand the card back and confirm the OS left the GPT alone.

    Releasing the volume locks lets Windows re-read the disk, which is the
    moment it used to rewrite the partition table. If it did, repair it once
    (from the intact backup) and check again.
    """
    released = release_windows_volumes(target)
    if released:
        print("Volumes released: " + ", ".join(released), flush=True)
    time.sleep(settle)
    size = device_size(target)
    with open_target(write_target) as dst:
        status = gpt_status(dst, size)
    if status["ok"]:
        print("Partition table after Windows re-read the card: OK", flush=True)
        return True
    print("WARNING: Windows changed the partition table after the volumes were "
          "released:", flush=True)
    print_gpt_status(status)
    if not repair_allowed:
        return False
    unmount_windows_device(target)
    try:
        with open_target(write_target) as dst:
            result = repair_gpt(dst, size)
        for action in result["actions"]:
            print(f"  repaired: {action}", flush=True)
    except GptError as exc:
        print(f"  could not repair it: {exc}", flush=True)
    released = release_windows_volumes(target)
    time.sleep(settle)
    with open_target(write_target) as dst:
        status = gpt_status(dst, size)
    print("Partition table after repair: " + ("OK" if status["ok"] else "PROBLEM"),
          flush=True)
    print_gpt_status(status)
    return status["ok"]


def cmd_fix_gpt(args):
    """Check or repair the partition table of a card flashed by any tool."""
    target = args.device
    if is_block_device(target) and is_windows() and is_internal_device(target):
        sys.exit(f"{target} is the machine's own or an internal disk; the burner "
                 "only touches SD/MMC/USB cards.")
    ensure_elevated(target, "Checking" if args.check else "Repairing the partition table of")
    if is_block_device(target):
        size = device_size(target)
        if not size:
            sys.exit(f"cannot determine the size of {target}")
        if not args.check:
            ensure_unmounted(target)
    else:
        size = os.path.getsize(target)
    raw = raw_device_path(target)
    try:
        with open_target(raw) as fh:
            status = gpt_status(fh, size)
            print(f"{target}: partition table " + ("OK" if status["ok"] else "DAMAGED"))
            print_gpt_status(status)
            if status["ok"] or args.check:
                if args.check and not status["ok"]:
                    sys.exit(1)
                return
            result = repair_gpt(fh, size)
    except GptError as exc:
        sys.exit(f"cannot repair {target}: {exc}")
    except OSError as exc:
        sys.exit(f"cannot open {target}: {exc}\n{permission_hint(target, exc)}")
    for action in result["actions"]:
        print(f"  repaired: {action}")
    after = result["status_after"]
    print("Partition table after repair: " + ("OK" if after["ok"] else "PROBLEM"))
    print_gpt_status(after)
    if is_windows() and is_block_device(target):
        if not check_partition_table_after_release(target, raw):
            sys.exit(1)
    elif not after["ok"]:
        sys.exit(1)
    print("Done.")


def rerun_elevated():
    """Re-run this exact command as administrator and stream its output.

    `Start-Process -Verb RunAs` detaches the child's console, so its stdout is
    redirected to a temp file which we tail and echo. The child sees
    KNULLI_BURNER_ELEVATED=1 and does not try to elevate again. Returns the
    child's exit code.
    """
    if getattr(sys, "frozen", False):
        cmd = [sys.executable] + sys.argv[1:]
    else:
        cmd = [sys.executable, "-m", "burner.cli"] + sys.argv[1:]
    proc, output = elevated_popen(cmd, env={"KNULLI_BURNER_ELEVATED": "1"})
    for line in iter_child_output(proc, output):
        sys.stdout.write(line)
        sys.stdout.flush()
    return proc.wait()


def cmd_flash(args):
    if args.model and args.model != SELECT:
        known = {slug for slug, _l, _c, _g in H700_DEVICES}
        if args.model not in known:
            sys.exit(f"unknown model '{args.model}'; use knulli-burner models")

    # The process that actually writes is not this one: on Windows the elevated
    # child is started by Start-Process and does not inherit the GUI's working
    # directory, so every path handed to it has to be absolute.
    if not args.image.startswith(("http://", "https://")):
        args.image = os.path.abspath(args.image)
    if args.target_file:
        args.target_file = os.path.abspath(args.target_file)
    if args.cancel_file:
        args.cancel_file = os.path.abspath(args.cancel_file)

    target = args.target or args.target_file
    if not target:
        sys.exit("give --target <device> or --target-file <path>")

    # Never write to the machine's own disk. This is checked in the unprivileged
    # parent, before any download, UAC prompt or dismount.
    if is_windows() and is_block_device(target) and is_internal_device(target):
        sys.exit(f"{target} is the machine's own or an internal disk. The burner "
                "only writes SD/MMC/USB cards; pick one from "
                "`knulli-burner devices`.")

    # Resolve the image *before* asking for elevation or dismounting anything:
    # a missing or misspelled image should not cost the user a UAC prompt and a
    # dismounted card.
    def cancel():
        return cancel_requested(args.cancel_file)

    def download_progress(done, total):
        if cancel():
            raise Cancelled("download cancelled")
        if args.progress_json:
            print(f"PROGRESS D {done} {total}", flush=True)
        else:
            print(f"  {human(done)} / {human(total)}", flush=True)

    try:
        image = resolve_image(args.image, progress=download_progress)
    except Cancelled:
        print("Cancelled before anything was written.", flush=True)
        return
    source = image  # the compressed original, for the sidecar checksum
    flat = None
    try:
        if image.endswith(".gz"):
            # Uncompress once into the cache: read-back repair needs random access
            # to the raw image, and subsequent flashes reuse the flat file. This is
            # minutes of CPU on a big image, so it reports its own progress — the
            # bar would otherwise sit at whatever the download left behind.
            flat = image[:-3]
            if not os.path.exists(flat):
                comp_size = os.path.getsize(image)
                print(f"Decompressing {human(comp_size)} gz into cache ...", flush=True)
                # The decompressed size is unknown up front; report against the
                # compressed size so the bar still moves monotonically towards 100%
                # (gzip text/images expand well past 1:1, so it saturates early —
                # the phase label carries the real state).
                def unprogress(done, _total):
                    if cancel():
                        raise Cancelled("decompression cancelled")
                    if args.progress_json:
                        print(f"PROGRESS U {done} {comp_size}", flush=True)

                with gzip.open(image, "rb") as src, open(flat + ".part", "wb") as dst:
                    while True:
                        if cancel():
                            raise Cancelled("decompression cancelled")
                        block = src.read(1 << 20)
                        if not block:
                            break
                        dst.write(block)
                        unprogress(dst.tell(), comp_size)
                os.replace(flat + ".part", flat)
            image = flat
    except Cancelled:
        # A half-decompressed cache file must not survive a cancel.
        if flat:
            try:
                os.remove(flat + ".part")
            except OSError:
                pass
        print("Cancelled before anything was written.", flush=True)
        return
    image_size = os.path.getsize(image)
    print(f"Image : {image} ({human(image_size)})")
    print(f"Target: {target}")
    if args.model and args.model != SELECT:
        print(f"Board : {args.model} will be pinned in the boot partition")
    else:
        print("Board : not pinned (generic card, onboard switcher)")

    # Windows: a physical drive can only be opened by an administrator. Re-run
    # ourselves through UAC once and stream the child's progress back out.
    ensure_elevated(target, "Writing to")

    # Never flash through mounted volumes (req 10): unmount automatically.
    if is_block_device(target):
        ensure_unmounted(target)
        size = device_size(target)
        if size == 0:
            print(f"WARNING: could not determine the size of {target}; "
                  "skipping the 16 GB minimum check", flush=True)
        elif size < MIN_CARD_BYTES and not args.force:
            sys.exit(f"target {target} is {human(size)}; minimum is 16 GB "
                     f"(use --force to override)")
        elif size > MAX_DEFAULT_SIZE:
            print(f"WARNING: {target} is {human(size)} — that looks like an "
                  "external drive, not an SD card. Flashing overwrites the "
                  "entire disk.", flush=True)

    # macOS bulk writes/reads go through the raw character device: /dev/rdiskN
    # bypasses the buffered block layer and is several times faster than
    # /dev/diskN. Unmount and size checks still use the diskN identifier.
    write_target = raw_device_path(target)

    # Prove the dismount took effect before writing a single byte: a volume the
    # mount manager still holds makes every overlapping chunk fail, which looks
    # like a flash that stops at the partition boundary.
    if is_windows() and is_block_device(write_target) and elevated_already():
        blocked = blocked_windows_ranges(write_target)
        if blocked:
            ranges = ", ".join(f"{human(off)} .. {human(off + size)}"
                               for off, size in blocked)
            print(f"WARNING: Windows still holds volume(s) on {write_target} "
                  f"({ranges}). The write will re-lock them as it goes.", flush=True)

    countdown = args.countdown
    try:
        for i in range(countdown, 0, -1):
            if cancel():
                print("\nCancelled before anything was written.", flush=True)
                return
            print(f"  starting in {i}s (Ctrl-C to cancel)", flush=True)
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nCancelled before anything was written.", flush=True)
        return

    # Stream the image; optionally verify the checksum first. Sidecars in
    # the knulli releases hash the file as published (i.e. the compressed
    # .img.gz), so validate the raw file, not the gunzipped stream.
    side = sidecar_checksum(source)
    if side:
        print(f"Checksum of source ({side[0]}) ...")
        with open(source, "rb") as raw:
            if not check_stream(raw, side[0], side[1]):
                sys.exit("source image checksum does not match the sidecar file")
    # `written` is only known when flash() returns, so the byte count reported by
    # the failure messages comes from the progress callback: a write that dies at
    # 32 MiB must not be reported as "failed after 0.0 B".
    progress_state = {"done": 0}

    def progress_cb(done, _len):
        progress_state["done"] = done
        if args.progress_json:
            print(f"PROGRESS W {done} {image_size}", flush=True)

    written = 0
    records = []

    def announce_flush():
        # The last chunks are in the page cache; pushing them to the card can
        # take tens of seconds. Announce it so the GUI does not sit at 100%
        # "Flashing image…" while the flush runs.
        if args.progress_json:
            print("PHASE FLUSHING", flush=True)

    try:
        with open_image(image) as src, open_target(write_target) as dst:
            written, records = flash(src, dst, progress=progress_cb,
                                     should_cancel=cancel,
                                     recovery=write_recovery(write_target),
                                     pre_flush=announce_flush)
        if written < image_size:
            print(f"\nFlash interrupted after {human(written)} — the target is partially "
                  "written. Re-flash to recover.", flush=True)
            sys.exit(1)
        print(f"Flashed {human(written)}", flush=True)
        if is_windows() and is_block_device(target):
            print("Note: Explorer will offer to 'Format' the knulli storage "
                  "partitions after the flash — decline, they are not FAT.",
                  flush=True)
    except KeyboardInterrupt:
        print(f"\nFlash interrupted after {human(progress_state['done'])} — the target "
              "is partially written. Re-flash to recover.", flush=True)
        sys.exit(1)
    except OSError as exc:
        print(f"\nWrite failed after {human(progress_state['done'])}: {exc} — the target may have "
              "been removed or swapped mid-flash.", flush=True)
        sys.exit(1)

    def verify_cb(done, total):
        if args.progress_json:
            print(f"PROGRESS V {done} {total}", flush=True)
        else:
            pct = 100.0 * done / total if total else 0
            print(f"\rVerifying read-back: {human(done)} / {human(total)} ({pct:.0f}%)",
                  end="", flush=True)

    if args.verify:
        try:
            # Inside the try so a cancel that lands here (the GUI emits its
            # "verifying" phase from the line below, i.e. before this settle)
            # is handled gracefully instead of killing the child with an
            # uncaught KeyboardInterrupt — which would surface as exit -2 and
            # skip the model pin even though the write itself is complete.
            time.sleep(1.0)  # let the reader settle after fsync before read-back
            print("Verifying read-back ...", flush=True)
            with open_target(write_target) as dst:
                failures = verify(dst, records, progress=verify_cb, should_cancel=cancel)
                print()
        except KeyboardInterrupt:
            print("\nVerification cancelled by user — the flash itself is complete; "
                  "read-back check skipped.", flush=True)
        else:
            if cancel():
                print("\nVerification cancelled by user — the flash itself is complete; "
                      "read-back check skipped.", flush=True)
            elif failures:
                count = len(failures)
                print(f"\n{count} chunk(s) mismatched on read-back; rewriting them "
                      "from the source ...", flush=True)
                try:
                    with open(image, "rb") as src, open_target(write_target) as dst:
                        failures = repair(src, dst, records, failures,
                                         recovery=write_recovery(write_target))
                except OSError as exc:
                    sys.exit(f"repair failed: {exc}")
                if failures:
                    detail = ", ".join(f"{f[0]} ({human(f[1])})" for f in failures[:5])
                    sys.exit(f"verification FAILED at {len(failures)} chunk(s): {detail}\n"
                            "The reader/card is dropping writes; try a different "
                            "SD card or a different reader.")
                print(f"Verification: OK ({count} chunk(s) repaired)", flush=True)
            else:
                print("Verification: OK", flush=True)

    if args.model and args.model != SELECT:
        # Reaching this point means the whole image was written. A cancel during
        # the read-back pass skips verification but must still pin the model:
        # the card is otherwise unbootable on a specific board.
        if cancel():
            print("Board-model pinning still applied (read-back was skipped).",
                  flush=True)
        # Windows re-mounts the new FAT volume as soon as the flash makes it
        # valid. Take it offline again, otherwise the OS can flush cached
        # sectors straight over the bytes the patcher just wrote.
        if is_windows() and is_block_device(target) and elevated_already():
            released = unmount_windows_device(target)
            if released:
                print(f"Took the re-mounted volumes offline before pinning: "
                      f"{', '.join(released)}", flush=True)
        with open_target(write_target) as dst:
            result = patch_boot_partition(dst, args.model)
            print(f"Pinned boot partition: knulli.device={result['model']} "
                  f"(was {result['previous_device'] or 'absent'})")
            for warning in result["warnings"]:
                print(f"  note: {warning}")
            state = show_boot_partition_state(dst)
            print("Boot partition state:")
            for key in ("knulli.device", "knulli.env", "extlinux_default"):
                print(f"  {key}: {state[key]}")
            check = verify_boot_partition(dst)
            print("Boot partition self-check: " + ("OK" if check["ok"] else "PROBLEM"))
            for problem in check["problems"]:
                print(f"  {problem}")
            for note in check["notes"]:
                print(f"  note: {note}")

    if is_block_device(target):
        if args.keep_image_gpt:
            print("Partition table left exactly as in the image (--keep-image-gpt); "
                  "Windows may rewrite it - check with `knulli-burner fix-gpt "
                  f"--check --device {target}`", flush=True)
        else:
            finalize_partition_table(target, write_target)
        if is_windows() and elevated_already():
            if not check_partition_table_after_release(
                    target, write_target, repair_allowed=not args.keep_image_gpt):
                sys.exit("the partition table is not valid; the card will not boot. "
                         f"Run: knulli-burner fix-gpt --device {target}")

    print("Done.")


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    # A bare invocation launches the GUI; everything else stays an explicit
    # subcommand so scripts and headless use are unaffected.
    if not list(argv):
        argv = ["gui"]
    parser = argparse.ArgumentParser(prog="knulli-burner", description="KNULLI SD card burner")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("devices", help="list candidate target devices")
    p.add_argument("--all", action="store_true",
                   help="also list external drives larger than 256 GB")
    p.set_defaults(func=cmd_devices)

    p = sub.add_parser("unmount", help="unmount a target device and its partitions")
    p.add_argument("--device", required=True, help="e.g. /dev/sdb")
    p.set_defaults(func=cmd_unmount)

    p = sub.add_parser("models", help="list supported models (every board)")
    p.add_argument("--board", help="only list this board/chip, e.g. h700, a133, rk3566")
    p.set_defaults(func=cmd_models)

    p = sub.add_parser("images", help="list knulli release and local images (all boards)")
    p.add_argument("--local-dir", help="also scan a local directory for images "
                                       "(subdirectories included)")
    p.add_argument("--board", help="only list this board/chip, e.g. h700, a133, rk3566")
    p.add_argument("--release-type", choices=("stable", "github", "beta", "development"),
                   help="filter by channel; 'github' is an alias for stable public releases")
    p.add_argument("--all", action="store_true",
                   help="(deprecated) every board is listed by default now")
    p.set_defaults(func=cmd_images)

    p = sub.add_parser("download", help="download an image from the knulli releases")
    p.add_argument("--name", help="release asset name, e.g. knulli-h700-universal-....img.gz")
    p.add_argument("--url", help="direct download URL")
    p.add_argument("--dest-dir", help=f"cache directory (default {DEFAULT_CACHE_DIR})")
    p.set_defaults(func=cmd_download)

    p = sub.add_parser("patch", help="pin a board model on an already-flashed knulli card")
    p.add_argument("--device", required=True, help="block device, e.g. /dev/sdb")
    p.add_argument("--model", required=True, help="H700 board slug (or 'select')")
    p.set_defaults(func=cmd_patch)

    p = sub.add_parser("flash", help="flash an image to a device")
    p.add_argument("--image", required=True, help=".img or .img.gz")
    p.add_argument("--target", help="block device, e.g. /dev/sdb")
    p.add_argument("--target-file", help="write to a file (testing)")
    p.add_argument("--model", help="H700 board slug to pin (or 'select' for generic)")
    p.add_argument("--verify", action="store_true", default=True, help="verify after flash (default)")
    p.add_argument("--no-verify", dest="verify", action="store_false")
    p.add_argument("--countdown", type=int, default=10, help="seconds before writing starts (0 to skip)")
    p.add_argument("--force", action="store_true", help="allow targets smaller than 16 GB")
    p.add_argument("--progress-json", action="store_true",
                   help="print machine-readable PROGRESS <done> <total> lines (used by the GUI)")
    p.add_argument("--cancel-file", help="stop when this file contains 'cancel' "
                                         "(the GUI uses it because Ctrl-C cannot be "
                                         "sent to a process on Windows)")
    p.add_argument("--keep-image-gpt", action="store_true",
                   help="do not move the backup GPT to the end of the card (byte-exact "
                        "image; Windows is then likely to damage the partition table)")
    p.set_defaults(func=cmd_flash)

    p = sub.add_parser("fix-gpt", help="check/repair a card's partition table (e.g. one "
                                       "Windows rewrote after another tool flashed it)")
    p.add_argument("--device", required=True,
                   help=r"card, e.g. /dev/sdb or \\.\PhysicalDrive1 (or an image file)")
    p.add_argument("--check", action="store_true", help="only report; exit 1 if damaged")
    p.set_defaults(func=cmd_fix_gpt)

    p = sub.add_parser("gui", help="launch the graphical burner")
    p.add_argument("--local-dir", action="append", default=[],
                   help="extra directory to scan for local images (repeatable)")
    p.add_argument("--selftest", action="store_true",
                   help="build the GUI and exit without opening a window")
    p.add_argument("--selftest-flash", metavar="WORKDIR",
                   help="run a small end-to-end flash+verify in WORKDIR")
    p.add_argument("--no-logo", action="store_true",
                   help="start the window without the knulli logo badge")
    p.add_argument("--theme", choices=("dark", "light", "system"),
                   help="widget palette: dark (Linux default), light, or system")
    p.set_defaults(func=cmd_gui)

    args = parser.parse_args(argv)
    try:
        args.func(args)
    finally:
        # Whatever happened, the volumes we locked must be handed back to the OS
        # or the card stays invisible to Explorer and locked for other programs.
        # (A successful flash has already released them; this is a no-op then.)
        target = getattr(args, "target", None) or getattr(args, "device", None)
        if is_windows() and target and is_block_device(target):
            released = release_windows_volumes(target)
            if released:
                print("Volumes released: " + ", ".join(released), flush=True)


if __name__ == "__main__":
    main()
