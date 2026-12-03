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
import shutil
import subprocess
import sys
import time
import urllib.request

from .bootpatch import patch_boot_partition, show_boot_partition_state
from .devices import (
    MAX_DEFAULT_SIZE,
    device_size,
    list_devices,
    mounted_devices_for,
    raw_device_path,
    unmount_device,
)
from .images import (
    DEFAULT_CACHE_DIR,
    download_image,
    list_release_images,
    local_images,
    open_image,
    sidecar_checksum,
    check_stream,
)
from .models import H700_DEVICES, SELECT
from .writer import flash, repair, verify

MIN_CARD_BYTES = 16 * 1024 * 1024 * 1024  # requirement: minimum 16 GB card


def human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def cmd_gui(args):
    argv = []
    for d in args.local_dir:
        argv += ["--local-dir", d]
    if args.selftest:
        argv.append("--selftest")
    if args.selftest_flash:
        argv += ["--selftest-flash", args.selftest_flash]
    if args.no_banner:
        argv.append("--no-banner")
    if args.theme:
        argv += ["--theme", args.theme]
    from .gui import main as gui_main

    sys.exit(gui_main(argv))


def cmd_unmount(args):
    mounts = mounted_devices_for(args.device)
    if not mounts:
        print(f"{args.device} has no mounted partitions")
        return
    unmounted = unmount_device(args.device)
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
        print(f"{d['path']}: {d['name']}  {human(d['size'])}  removable={d['removable']}")
    if not args.all:
        print("(external drives over 256 GB are hidden by default; "
              "rerun with --all to list them)")


def cmd_models(_args):
    print("H700 models a knulli card supports:")
    for slug, label, _cls, logo in H700_DEVICES:
        print(f"  {slug:12}  {label}  (logo {logo})")
    print(f"  {SELECT:12}  generic card: onboard device switcher picks the board")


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
                        with urllib.request.urlopen(sc["url"], timeout=15) as resp:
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
        return spec
    for img in local_images(DEFAULT_CACHE_DIR):
        if img["name"] == spec:
            return img["path"]
    sys.exit(f"image '{spec}' not found locally; download it first: "
            f"knulli-burner download --name {spec}")


def cmd_images(args):
    rows = []
    if args.local_dir:
        for img in local_images(args.local_dir):
            rows.append((img["name"], img.get("release", "local"), img["size"], img["universal"], "local"))
    try:
        releases = list_release_images()
    except OSError as exc:
        print(f"could not list releases ({exc}); using local images only",
              file=sys.stderr)
        releases = []
    for a in releases:
        if args.local_dir and a["name"] in {r[0] for r in rows}:
            continue
        rows.append((a["name"], a["release"], a["size"], a["universal"], "release"))
    if not args.all:
        rows = [r for r in rows if r[0].startswith("knulli-h700")]
    if not rows:
        print("No images found.")
        return
    for name, release, size, universal, source in rows:
        tag = "universal" if universal else "device-specific"
        print(f"{release:12} {name:52} {human(size):8} {tag:16} [{source}]")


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

        with urllib.request.urlopen(sidecar["url"], timeout=15) as resp:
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
    """macOS gates raw block-device access behind Full Disk Access (TCC),
    even for root: explain it plainly when we hit EPERM."""
    if sys.platform == "darwin" and target.startswith("/dev/") and getattr(exc, "errno", 0) == 1:
        return ("\nmacOS privacy protection is blocking raw access to the card.\n"
                "  1. System Settings -> Privacy & Security -> Full Disk Access\n"
                "  2. Add the app running knulli-burner (Terminal, iTerm, or the app\n"
                "     you launched it from) and restart the app.\n"
                "  Running knulli-burner from Terminal.app usually works immediately.")
    return ""


def open_target(target, retries=3):
    """Open the flash target for writing. Block devices must already exist;
    plain files (used for testing) are created if missing.

    macOS auto-mounts a card's FAT partition as soon as it becomes valid, and
    then a raw write open fails with EBUSY (errno 16) — this is what killed the
    mid-verify repair. When that happens, unmount again and retry.
    """
    for attempt in range(retries):
        try:
            return open(target, "r+b")
        except FileNotFoundError:
            if target.startswith("/dev/"):
                raise
            return open(target, "wb")
        except PermissionError as exc:
            hint = permission_hint(target, exc)
            raise OSError(f"cannot open {target}: {exc}\n{hint}") from exc
        except OSError as exc:
            if exc.errno == 16 and attempt < retries - 1:
                print("target busy (macOS re-mounted the card); unmounting and "
                      "retrying ...", flush=True)
                if target.startswith("/dev/"):
                    ensure_unmounted(target.replace("rdisk", "disk"))
                time.sleep(1)
                continue
            raise


def ensure_unmounted(target):
    """Raw writes need the volume offline: unmount the target automatically.

    diskutil/umount work unprivileged, so this runs before elevation.
    """
    if not target.startswith("/dev/"):
        return
    if mounted_devices_for(target):
        unmounted = unmount_device(target)
        if mounted_devices_for(target):
            sys.exit(f"{target} is mounted and could not be unmounted; close "
                     f"anything using it or run: knulli-burner unmount --device {target}")
        print(f"Unmounted {target}: {', '.join(unmounted)}", flush=True)


def cmd_patch(args):
    """Pin a board model on an already-flashed knulli card (no re-flash)."""
    target = args.device
    known = {slug for slug, _l, _c, _g in H700_DEVICES} | {SELECT}
    if args.model not in known:
        sys.exit(f"unknown model '{args.model}'; use knulli-burner models")
    ensure_unmounted(target)
    raw = raw_device_path(target)
    try:
        with open_target(raw) as fh:
            result = patch_boot_partition(fh, args.model)
            state = show_boot_partition_state(fh)
    except OSError as exc:
        sys.exit(f"cannot open {target}: {exc}\n{permission_hint(target, exc)}")
    print(f"Pinned {target}: knulli.device={result['model']} "
          f"(was {result['previous_device'] or 'absent'})")
    for warning in result["warnings"]:
        print(f"  note: {warning}")
    print("Read-back state:")
    for key in ("knulli.device", "knulli.env", "extlinux_default"):
        print(f"  {key}: {state[key]}")
    print("Done.")


def cmd_flash(args):
    if args.model and args.model != SELECT:
        known = {slug for slug, _l, _c, _g in H700_DEVICES}
        if args.model not in known:
            sys.exit(f"unknown model '{args.model}'; use knulli-burner models")

    target = args.target or args.target_file
    if not target:
        sys.exit("give --target <device> or --target-file <path>")

    # Never flash through mounted volumes (req 10): unmount automatically.
    if target.startswith("/dev/"):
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

    def download_progress(done, total):
        if args.progress_json:
            print(f"PROGRESS D {done} {total}", flush=True)
        else:
            print(f"  {human(done)} / {human(total)}", flush=True)

    image = resolve_image(args.image, progress=download_progress)
    if image.endswith(".gz"):
        # Uncompress once into the cache: read-back repair needs random access
        # to the raw image, and subsequent flashes reuse the flat file.
        flat = image[:-3]
        if not os.path.exists(flat):
            print(f"Decompressing {human(os.path.getsize(image))} gz into cache ...",
                  flush=True)
            with gzip.open(image, "rb") as src, open(flat + ".part", "wb") as dst:
                shutil.copyfileobj(src, dst, 1 << 20)
            os.replace(flat + ".part", flat)
        image = flat
    image_size = os.path.getsize(image)
    print(f"Image : {image} ({human(image_size)})")
    print(f"Target: {target}")
    if args.model and args.model != SELECT:
        print(f"Board : {args.model} will be pinned in the boot partition")
    else:
        print("Board : not pinned (generic card, onboard switcher)")

    countdown = args.countdown
    try:
        for i in range(countdown, 0, -1):
            print(f"  starting in {i}s (Ctrl-C to cancel)", flush=True)
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nCancelled before anything was written.", flush=True)
        return

    # Stream the image; optionally verify the checksum first. Sidecars in
    # the knulli releases hash the file as published (i.e. the compressed
    # .img.gz), so validate the raw file, not the gunzipped stream.
    side = sidecar_checksum(args.image)
    if side:
        print(f"Checksum of source ({side[0]}) ...")
        with open(args.image, "rb") as raw:
            if not check_stream(raw, side[0], side[1]):
                sys.exit("source image checksum does not match the sidecar file")
    def progress_cb(done, _len):
        if args.progress_json:
            print(f"PROGRESS W {done} {image_size}", flush=True)

    written = 0
    records = []
    try:
        with open_image(image) as src, open_target(write_target) as dst:
            written, records = flash(src, dst, progress=progress_cb)
        print(f"Flashed {human(written)}", flush=True)
    except KeyboardInterrupt:
        print(f"\nFlash interrupted after {human(written)} — the target is partially "
              "written. Re-flash to recover.", flush=True)
        sys.exit(1)
    except OSError as exc:
        print(f"\nWrite failed after {human(written)}: {exc} — the target may have "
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
        time.sleep(1.0)  # let the reader settle after fsync before read-back
        try:
            print("Verifying read-back ...", flush=True)
            with open_target(write_target) as dst:
                failures = verify(dst, records, progress=verify_cb)
            print()
        except KeyboardInterrupt:
            print("\nVerification cancelled by user — the flash itself is complete; "
                  "read-back check skipped.", flush=True)
        else:
            if failures:
                count = len(failures)
                print(f"\n{count} chunk(s) mismatched on read-back; rewriting them "
                      "from the source ...", flush=True)
                try:
                    with open(image, "rb") as src, open_target(write_target) as dst:
                        failures = repair(src, dst, records, failures)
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
        with open_target(write_target) as dst:
            result = patch_boot_partition(dst, args.model)
            print(f"Pinned boot partition: knulli.device={result['model']} "
                  f"(was {result['previous_device'] or 'absent'})")
            state = show_boot_partition_state(dst)
            print("Boot partition state:")
            for key in ("knulli.device", "knulli.env", "extlinux_default"):
                print(f"  {key}: {state[key]}")

    print("Done.")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="knulli-burner", description="KNULLI SD card burner")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("devices", help="list candidate target devices")
    p.add_argument("--all", action="store_true",
                   help="also list external drives larger than 256 GB")
    p.set_defaults(func=cmd_devices)

    p = sub.add_parser("unmount", help="unmount a target device and its partitions")
    p.add_argument("--device", required=True, help="e.g. /dev/sdb")
    p.set_defaults(func=cmd_unmount)

    p = sub.add_parser("models", help="list supported models")
    p.set_defaults(func=cmd_models)

    p = sub.add_parser("images", help="list knulli release images")
    p.add_argument("--local-dir", help="also scan a local directory for images")
    p.add_argument("--all", action="store_true", help="show non-H700 images too")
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
    p.set_defaults(func=cmd_flash)

    p = sub.add_parser("gui", help="launch the graphical burner")
    p.add_argument("--local-dir", action="append", default=[],
                   help="extra directory to scan for local images (repeatable)")
    p.add_argument("--selftest", action="store_true",
                   help="build the GUI and exit without opening a window")
    p.add_argument("--selftest-flash", metavar="WORKDIR",
                   help="run a small end-to-end flash+verify in WORKDIR")
    p.add_argument("--no-banner", action="store_true",
                   help="start the window without the knulli banner image")
    p.add_argument("--theme", choices=("dark", "light", "system"),
                   help="widget palette: dark (Linux default), light, or system")
    p.set_defaults(func=cmd_gui)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
