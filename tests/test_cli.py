import os

import pytest

from burner import cli
from burner.models import SELECT


def test_bare_invocation_launches_gui(monkeypatch):
    """`knulli-burner` with no subcommand opens the GUI."""
    seen = []
    monkeypatch.setattr(cli, "cmd_gui", lambda args: seen.append(args))
    cli.main([])
    assert len(seen) == 1
    assert seen[0].command == "gui"


def test_explicit_subcommands_still_win(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "cmd_models", lambda args: seen.append(args))
    cli.main(["models"])
    assert len(seen) == 1 and seen[0].command == "models"


def test_models_lists_every_board(capsys):
    """`models` shows the whole catalog, not just the H700 boards."""
    cli.main(["models"])
    out = capsys.readouterr().out
    assert "rg35xx-plus" in out          # h700
    assert "trimui-brick" in out         # a133
    assert "r36s" in out                 # rk3326
    assert "rp5" in out                  # qualcomm smgen
    assert "rg-rotate" in out            # t618
    assert SELECT in out


def test_models_board_filter(capsys):
    cli.main(["models", "--board", "h700"])
    out = capsys.readouterr().out
    assert "rg35xx-plus" in out and SELECT in out
    assert "trimui-brick" not in out and "r36s" not in out

    # rk3566 and rk3568 are one family: either name lists the same devices
    cli.main(["models", "--board", "rk3566"])
    out = capsys.readouterr().out
    assert "miyoo-flip" in out and "powkiddy-rgb30" in out

    with pytest.raises(SystemExit):
        cli.main(["models", "--board", "nosuchchip"])


def test_ensure_unmounted_auto_unmounts(monkeypatch):
    mounts = [("/dev/disk15s1", "/Volumes/KNULLI")]

    def mounted(target):
        return list(mounts)

    def unmount(target):
        out = [m for _d, m in mounts]
        mounts.clear()
        return out

    monkeypatch.setattr(cli, "mounted_devices_for", mounted)
    monkeypatch.setattr(cli, "unmount_device", unmount)
    cli.ensure_unmounted("/dev/disk15")
    assert not mounts
    # file targets are skipped entirely
    assert cli.ensure_unmounted("/tmp/card.bin") is None


def test_ensure_unmounted_exits_when_busy(monkeypatch):
    monkeypatch.setattr(cli, "mounted_devices_for",
                        lambda target: [("/dev/disk15s1", "/Volumes/KNULLI")])
    monkeypatch.setattr(cli, "unmount_device", lambda target: [])
    monkeypatch.setattr(os, "name", "posix")
    with pytest.raises(SystemExit):
        cli.ensure_unmounted("/dev/disk15")


def test_ensure_unmounted_defers_to_the_elevated_child_on_windows(monkeypatch):
    """Windows cannot dismount a volume without administrator rights, so the
    unprivileged CLI warns and lets the UAC child take the volumes offline."""
    monkeypatch.setattr(cli, "mounted_devices_for",
                        lambda target: [("\\.\\PhysicalDrive4", "Z:")])
    monkeypatch.setattr(cli, "unmount_device", lambda target: [])
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(cli, "is_root", lambda: False)
    cli.ensure_unmounted("\\\\.\\PhysicalDrive4")  # must not exit


def test_ensure_unmounted_locks_volumes_when_elevated(monkeypatch):
    """Dropping the drive letter is not enough on Windows: the OS refuses raw
    writes inside a mounted volume, so the elevated path must lock+dismount."""
    taken = []
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(cli, "elevated_already", lambda: True)
    monkeypatch.setattr(cli, "unmount_device",
                        lambda target: taken.append(target) or ["Z:", "Y:"])
    cli.ensure_unmounted("\\\\.\\PhysicalDrive4")
    assert taken == ["\\\\.\\PhysicalDrive4"]


def test_main_always_releases_the_locked_volumes(monkeypatch):
    """Even when the flash raises or exits, the card's volumes must be handed
    back to the OS, otherwise the card stays invisible to Explorer."""
    released = []
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(cli, "cmd_unmount", lambda args: None)
    monkeypatch.setattr(cli, "release_windows_volumes",
                        lambda target: released.append(target))
    cli.main(["unmount", "--device", "\\\\.\\PhysicalDrive4"])
    assert released == ["\\\\.\\PhysicalDrive4"]


def test_resolve_image_url_downloads_to_cache(monkeypatch, tmp_path):
    url = ("https://github.com/knulli-cfw/knulli-linux/releases/download/"
           "20260511/knulli-h700-rg-cubexx-scarab-20260511.img.gz")
    dest = tmp_path / "knulli-h700-rg-cubexx-scarab-20260511.img.gz"

    calls = []

    def fake_download(u, d, expected=None, size_hint=None, progress=None):
        calls.append((u, d, expected, size_hint))
        with open(d, "wb") as fh:
            fh.write(b"imaginary-image")
        return d, 15

    monkeypatch.setattr(cli, "DEFAULT_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "download_image", fake_download)
    monkeypatch.setattr(cli, "list_release_images",
                        lambda: [{"url": url, "size": 15, "sidecar": None}])

    path = cli.resolve_image(url)
    assert path == str(dest)
    assert open(path, "rb").read() == b"imaginary-image"
    assert calls == [(url, str(dest), None, 15)]

    # second time uses the cache, no re-download
    cli.resolve_image(url)
    assert len(calls) == 1


def test_images_command_survives_rate_limit(monkeypatch, capsys):
    import argparse

    import burner.cli as c

    def boom(*a, **k):
        raise OSError("HTTP Error 403: rate limit exceeded")

    monkeypatch.setattr(c, "list_release_images", boom)
    c.cmd_images(argparse.Namespace(local_dir=None, board=None, release_type=None,
                                    all=True))


def test_images_command_lists_all_boards_and_filters(monkeypatch, capsys):
    import argparse

    import burner.cli as c

    releases = [
        {"name": "knulli-h700-universal-scarab-20260511.img.gz",
         "release": "20260511", "size": 10, "universal": True},
        {"name": "knulli-a133-powkiddy-devel-608f2ee-20261202.img.gz",
         "release": "", "size": 20, "universal": False},
    ]
    monkeypatch.setattr(c, "list_release_images", lambda: releases)

    def run(**kw):
        defaults = dict(local_dir=None, board=None, release_type=None, all=False)
        defaults.update(kw)
        c.cmd_images(argparse.Namespace(**defaults))
        return capsys.readouterr().out

    # every board is listed by default now (no --all needed)
    out = run()
    assert "knulli-h700" in out and "knulli-a133" in out
    # --board narrows to one chip
    out = run(board="a133")
    assert "knulli-a133" in out and "knulli-h700" not in out
    # --release-type filters by channel; devel builds are development
    out = run(release_type="development")
    assert "devel" in out and "scarab" not in out
    out = run(release_type="stable")
    assert "scarab" in out and "devel" not in out


def test_images_command_survives_rate_limit(monkeypatch, capsys):
    import argparse

    import burner.cli as c

    def boom(*a, **k):
        raise OSError("HTTP Error 403: rate limit exceeded")

    monkeypatch.setattr(c, "list_release_images", boom)
    c.cmd_images(argparse.Namespace(local_dir=None, board=None, release_type=None,
                                    all=True))
    out = capsys.readouterr()
    assert "could not list releases" in out.err
    assert "No images found." in out.out


def test_open_target_retries_when_busy(monkeypatch):
    import builtins
    import os
    import tempfile

    import burner.cli as c

    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "t.bin")
        with builtins.open(path, "wb") as fh:
            fh.write(b"seed")

        state = {"n": 0}
        real_open = builtins.open

        def flaky(p, mode="r"):
            state["n"] += 1
            if state["n"] == 1:
                raise OSError(16, "Resource busy")
            return real_open(p, mode)

        monkeypatch.setattr(builtins, "open", flaky)
        fh = c.open_target(path)
        fh.close()
        assert state["n"] == 2  # first attempt busy, second succeeds


def test_write_recovery_only_answers_windows_access_denials(monkeypatch, capsys):
    r"""Windows refuses raw writes that overlap a mounted volume. The recovery
    hook re-locks the volumes so the flash can continue, but it must stay quiet
    for every other kind of error and for plain file targets."""
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(cli, "elevated_already", lambda: True)
    unmounted = []
    monkeypatch.setattr(cli, "unmount_windows_device",
                        lambda device: (unmounted.append(device), ["D:"])[1])

    recover = cli.write_recovery("\\\\.\\PhysicalDrive1")
    assert recover is not None
    # ERROR_ACCESS_DENIED surfaces as errno 13, ERROR_INVALID_HANDLE as errno 9
    assert recover(OSError(9, "Bad file descriptor"), 33554432) is True
    assert recover(OSError(13, "Permission denied"), 41943040) is True
    assert recover(OSError(28, "No space left on device"), 0) is False
    assert cli.write_recovery("card.bin") is None
    assert unmounted == ["\\\\.\\PhysicalDrive1", "\\\\.\\PhysicalDrive1"]
    assert "Windows is holding a volume" in capsys.readouterr().out


def test_unmount_reports_a_windows_write_block(monkeypatch, capsys):
    r"""`unmount` is only successful if Windows actually lets raw writes through.
    A drive letter alone is not proof: the mount manager can still hold a volume
    and every overlapping chunk comes back as access denied."""
    import argparse

    monkeypatch.setattr(os, "name", "nt")
    device = "\\\\.\\PhysicalDrive1"
    monkeypatch.setattr(cli, "ensure_elevated", lambda target, verb: None)
    monkeypatch.setattr(cli, "mounted_devices_for", lambda d: [(d, "D:")])
    monkeypatch.setattr(cli, "unmount_device", lambda d: ["D:"])
    monkeypatch.setattr(cli, "blocked_windows_ranges",
                        lambda d: [(37748736, 5368709120)])

    with pytest.raises(SystemExit) as exc:
        cli.cmd_unmount(argparse.Namespace(device=device))
    assert "write-blocked" in str(exc.value)
    assert "36.0 MB .. 5.0 GB" in str(exc.value)

    monkeypatch.setattr(cli, "blocked_windows_ranges", lambda d: [])
    cli.cmd_unmount(argparse.Namespace(device=device))
    assert "raw writes allowed, volumes offline (D:)" in capsys.readouterr().out


def test_ensure_elevated_reruns_through_uac(monkeypatch, capsys):
    """A raw drive needs administrator rights: the CLI re-invokes itself once."""
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(cli, "is_root", lambda: False)
    calls = []
    monkeypatch.setattr(cli, "rerun_elevated", lambda: (calls.append(1), 0)[1])

    with pytest.raises(SystemExit) as exc:
        cli.ensure_elevated(r"\\.\PhysicalDrive4", "Writing to")
    assert exc.value.code == 0
    assert calls == [1]
    assert "administrator privileges" in capsys.readouterr().out

    # Already privileged, or the child we launched ourselves: no second prompt.
    monkeypatch.setattr(cli, "is_root", lambda: True)
    assert cli.ensure_elevated(r"\\.\PhysicalDrive4", "Writing to") is None
    monkeypatch.setenv("KNULLI_BURNER_ELEVATED", "1")
    monkeypatch.setattr(cli, "is_root", lambda: False)
    assert cli.ensure_elevated(r"\\.\PhysicalDrive4", "Writing to") is None
    monkeypatch.delenv("KNULLI_BURNER_ELEVATED")
    assert cli.ensure_elevated(r"C:\images\card.bin", "Writing to") is None


def test_flash_refuses_an_internal_disk(monkeypatch, capsys):
    """Requirement: never flash the machine's own drive."""
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(cli, "is_root", lambda: True)
    monkeypatch.setattr(cli, "is_internal_device", lambda target: True)
    monkeypatch.setattr(cli, "device_size", lambda target: 2000398934016)
    with pytest.raises(SystemExit) as exc:
        cli.cmd_flash(_flash_args(target=r"\\.\PhysicalDrive0", image="x.img.gz"))
    assert "internal disk" in str(exc.value)


def test_the_device_is_checked_before_any_download_or_prompt(monkeypatch, capsys):
    """The safety check and the image lookup both happen before the UAC prompt,
    so a bad target or a missing image never leaves the card dismounted."""
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(cli, "is_root", lambda: True)
    monkeypatch.setattr(cli, "is_internal_device", lambda target: True)
    calls = []
    monkeypatch.setattr(cli, "ensure_elevated", lambda *a: calls.append(a))
    monkeypatch.setattr(cli, "resolve_image", lambda spec, progress=None: calls.append(spec))
    with pytest.raises(SystemExit):
        cli.cmd_flash(_flash_args(target=r"\\.\PhysicalDrive0", image="nope.img.gz"))
    assert calls == []


def test_flash_accepts_a_card(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(cli, "is_internal_device", lambda target: False)
    monkeypatch.setattr(cli, "device_size", lambda target: 64424509440)
    monkeypatch.setattr(cli, "mounted_devices_for", lambda target: [])
    image = tmp_path / "card.img"
    image.write_bytes(b"\0" * 2048)
    out_file = tmp_path / "card.bin"
    cli.cmd_flash(_flash_args(target=None, target_file=str(out_file),
                              image=str(image), model=SELECT,
                              countdown=0, verify=False))
    assert "Flashed" in capsys.readouterr().out
    assert out_file.stat().st_size == 2048


def test_flash_reports_decompression_and_flush_progress(tmp_path, capsys):
    """A .gz source decompresses with its own progress channel (PROGRESS U) and
    the flush/fsync tail announces PHASE FLUSHING, so the GUI bar never sits at
    a stale percentage while real work happens."""
    import gzip

    payload = b"\x42" * 8192
    image = tmp_path / "knulli-h700-rg35xx-h-scarab-20260511.img.gz"
    with gzip.open(image, "wb") as fh:
        fh.write(payload)
    out_file = tmp_path / "card.bin"

    cli.main(["flash", "--image", str(image), "--target-file", str(out_file),
              "--countdown", "0", "--progress-json"])
    out = capsys.readouterr().out
    assert "PROGRESS U" in out, "decompression reported no progress"
    assert "PHASE FLUSHING" in out, "flush tail was not announced"
    # the announcement comes before the write completes, not after
    assert out.index("PHASE FLUSHING") < out.index("Flashed")
    assert out_file.read_bytes() == payload
    # the flat file is cached for re-flashes and read-back repair
    assert (tmp_path / "knulli-h700-rg35xx-h-scarab-20260511.img").exists()


def test_flash_decompression_can_be_cancelled(tmp_path, capsys):
    """Cancelling during decompression stops before any write and leaves no
    half-decompressed cache file behind."""
    import gzip

    image = tmp_path / "knulli-h700-devel-608f2ee-20261201.img.gz"
    with gzip.open(image, "wb") as fh:
        fh.write(b"\x42" * 4096)
    cancel = tmp_path / "cancel.txt"
    # The sentinel exists before the run starts: decompression must notice it
    # on its first poll and abort without touching the target.
    cancel.write_text("cancel", encoding="utf-8")
    out_file = tmp_path / "card.bin"

    cli.main(["flash", "--image", str(image), "--target-file", str(out_file),
              "--countdown", "0", "--progress-json", "--cancel-file", str(cancel)])
    out = capsys.readouterr().out
    assert "Cancelled" in out
    assert not out_file.exists()
    assert not (tmp_path / "knulli-h700-devel-608f2ee-20261201.img").exists()
    assert not (tmp_path / "knulli-h700-devel-608f2ee-20261201.img.part").exists()


def test_resolve_image_understands_relative_paths(tmp_path, monkeypatch):
    """The elevated child does not share the GUI's working directory, so a
    relative --image must be resolved absolutely instead of failing with
    "not found locally"."""
    image = tmp_path / "knulli-h700-universal-20261201.img"
    image.write_bytes(b"x")
    monkeypatch.chdir(tmp_path)
    assert cli.resolve_image("knulli-h700-universal-20261201.img") == os.path.abspath(str(image))


def test_resolve_image_finds_a_cached_image_by_name(tmp_path, monkeypatch):
    """Passing just the asset name picks it up from the cache directory."""
    monkeypatch.setattr(cli, "DEFAULT_CACHE_DIR", str(tmp_path))
    cached = tmp_path / "knulli-h700-universal-20261201.img.gz"
    cached.write_bytes(b"x")
    monkeypatch.chdir(tmp_path.parent)
    assert cli.resolve_image("knulli-h700-universal-20261201.img.gz") == str(cached)


def test_flash_makes_every_path_absolute(monkeypatch, tmp_path, capsys):
    """Regression: `flash --image ..\\..\\knulli-images\\x.img.gz` from the GUI
    reached the elevated child as a relative path, and the child's cwd is not the
    GUI's, so the write aborted with exit 1 after the card had already been
    dismounted."""
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(cli, "is_internal_device", lambda target: False)
    monkeypatch.setattr(cli, "device_size", lambda target: 64424509440)
    monkeypatch.setattr(cli, "mounted_devices_for", lambda target: [])
    monkeypatch.chdir(tmp_path)
    (tmp_path / "card.img").write_bytes(b"\0" * 2048)
    cli.cmd_flash(_flash_args(target=None, target_file="card.bin",
                              image="card.img", model=SELECT,
                              countdown=0, verify=False))
    out = capsys.readouterr().out
    assert "Flashed" in out
    assert os.path.isabs(tmp_path / "card.bin")
    assert (tmp_path / "card.bin").stat().st_size == 2048


def _flash_args(**kw):
    from argparse import Namespace
    args = Namespace(image="x.img.gz", target=None, target_file=None,
                     model=SELECT, countdown=0, verify=False, force=False,
                     progress_json=False, cancel_file=None)
    args.__dict__.update(kw)
    return args


def test_cancel_requested_reads_the_sentinel(tmp_path):
    path = tmp_path / "cancel.txt"
    assert cli.cancel_requested(None) is False
    assert cli.cancel_requested(str(path)) is False      # not written yet
    path.write_text("cancel", encoding="utf-8")
    assert cli.cancel_requested(str(path)) is True


def test_cancel_file_stops_the_countdown(tmp_path, capsys):
    """Cancel before the countdown finishes: nothing at all is written."""
    image = tmp_path / "image.bin"
    image.write_bytes(b"\x42" * 1024)
    target = tmp_path / "card.bin"
    cancel = tmp_path / "cancel.txt"
    cancel.write_text("cancel", encoding="utf-8")

    cli.main(["flash", "--image", str(image), "--target-file", str(target),
              "--countdown", "3", "--cancel-file", str(cancel)])
    out = capsys.readouterr().out
    assert "Cancelled before anything was written" in out
    assert not target.exists()


def test_flash_stops_midway_when_cancelled():
    """Cancel during the write: a partial card, and flash() reports how far it got."""
    import io

    from burner.writer import flash

    src = io.BytesIO(b"a" * 1000)
    dst = io.BytesIO()
    calls = [0]

    def should_cancel():
        calls[0] += 1
        return calls[0] > 3

    written, records = flash(src, dst, chunk=100, should_cancel=should_cancel)
    assert written == 300
    assert len(records) == 3
    assert dst.getvalue() == b"a" * 300


def test_verify_stops_when_cancelled():
    """Cancel during verification: no read-back, no failures reported."""
    import hashlib
    import io

    from burner.writer import verify

    data = b"abcd" * 8
    records = [(i * 4, 4, hashlib.sha256(data[i * 4:i * 4 + 4]).hexdigest())
               for i in range(8)]
    calls = [0]

    def should_cancel():
        calls[0] += 1
        return calls[0] > 2

    assert verify(io.BytesIO(data), records, should_cancel=should_cancel) == []
    assert calls[0] == 3  # two chunks read back, third poll stops the loop


def test_cancel_during_verify_still_pins_the_model(tmp_path, monkeypatch, capsys):
    """Requirement: cancelling the read-back pass must not drop the pin — the
    card is already written and would be unbootable without the model files."""
    from fixture_fat import make_knulli_fat, seed_knulli_boot_files
    from burner.fatfs import FatFS

    # A truncated knulli-geometry FAT: enough FAT and directory sectors to
    # patch, without the 5 GiB sparse padding the full fixture declares.
    source = make_knulli_fat(str(tmp_path / "image.img"))
    seed_knulli_boot_files(source)
    os.truncate(source, (32 + 2 * 8176 + 8 * 12) * 512)
    target = str(tmp_path / "card.bin")
    cancel = str(tmp_path / "cancel.txt")

    from burner import writer

    def verify_that_cancels(dst, records, progress=None, should_cancel=None):
        with open(cancel, "w") as fh:
            fh.write("cancel")
        return writer.verify(dst, records, progress=progress,
                             should_cancel=should_cancel)

    monkeypatch.setattr(cli, "verify", verify_that_cancels)

    cli.main(["flash", "--image", source, "--target-file", target,
              "--model", "rg-cubexx", "--countdown", "0",
              "--cancel-file", cancel])
    out = capsys.readouterr().out
    assert "Verification cancelled by user" in out
    assert "pinning still applied" in out
    assert "Pinned boot partition: knulli.device=rg-cubexx" in out
    assert "Boot partition self-check: OK" in out

    with open(target, "rb") as fh:
        assert FatFS(fh).read_file("knulli.device").strip() == b"rg-cubexx"


# ------------------------------------------------------------ partition table
def _write_gpt_card(path, image_sectors=4096, card_sectors=16384):
    """A small card file holding an image whose backup GPT ends at
    `image_sectors` - the state a byte-exact flash leaves on a bigger card."""
    import struct
    import zlib

    from burner.gpt import build_header, parse_header

    array = bytearray(128 * 128)
    array[0:16] = bytes(range(1, 17))
    struct.pack_into("<QQ", array, 32, 2048, 3071)
    array[56:56 + 8] = "boot".encode("utf-16-le")
    array = bytes(array)

    def header(my, alt, entry_lba, last_usable):
        h = bytearray(512)
        h[0:8] = b"EFI PART"
        struct.pack_into("<II", h, 8, 0x10000, 92)
        struct.pack_into("<QQQQ", h, 24, my, alt, 192, last_usable)
        struct.pack_into("<QIII", h, 72, entry_lba, 128, 128, zlib.crc32(array))
        return build_header(parse_header(bytes(h)))

    last = image_sectors - 1
    data = bytearray(card_sectors * 512)
    data[510:512] = b"\x55\xAA"
    data[446 + 4] = 0xEE
    struct.pack_into("<II", data, 446 + 8, 1, last)
    data[512:1024] = header(1, last, 160, last - 33)
    data[160 * 512:160 * 512 + len(array)] = array
    data[(last - 32) * 512:(last - 32) * 512 + len(array)] = array
    data[last * 512:(last + 1) * 512] = header(last, 1, last - 32, last - 33)
    with open(path, "wb") as fh:
        fh.write(bytes(data))
    return len(data)


def _status(path):
    from burner.gpt import gpt_status

    with open(path, "rb") as fh:
        return gpt_status(fh, os.path.getsize(path))


def test_flash_fits_the_partition_table_to_the_card(monkeypatch, tmp_path, capsys):
    card = str(tmp_path / "card.bin")
    size = _write_gpt_card(card)
    assert not _status(card)["ok"]          # backup in the middle of the card
    monkeypatch.setattr(cli, "device_size", lambda target: size)
    assert cli.finalize_partition_table(card, card) is True
    status = _status(card)
    assert status["ok"], status["problems"]
    assert status["primary"]["entry_lba"] == 160
    assert status["primary"]["alt_lba"] == size // 512 - 1
    assert "backup GPT moved from LBA 4095" in capsys.readouterr().out


def test_damage_done_by_windows_on_release_is_repaired(monkeypatch, tmp_path, capsys):
    r"""Releasing the volume locks is the moment Windows re-reads the card. If
    it rewrites the primary header (pointer into the boot package, as seen on a
    real card), the flash repairs it from the backup and checks again."""
    import struct

    from burner.gpt import build_header, parse_header

    card = str(tmp_path / "card.bin")
    size = _write_gpt_card(card)
    monkeypatch.setattr(cli, "device_size", lambda target: size)
    cli.finalize_partition_table(card, card)

    releases = []

    def windows_release(target):
        releases.append(target)
        if len(releases) == 1:   # Windows "repairs" the GPT on the first re-read
            with open(card, "r+b") as fh:
                fh.seek(512)
                hdr = parse_header(fh.read(512))
                fh.seek(512)
                fh.write(build_header(hdr, entry_lba=100))
        return ["D:"]

    monkeypatch.setattr(cli, "release_windows_volumes", windows_release)
    monkeypatch.setattr(cli, "unmount_windows_device", lambda target: ["D:"])
    assert cli.check_partition_table_after_release(card, card, settle=0) is True
    out = capsys.readouterr().out
    assert "Windows changed the partition table" in out
    assert "entry array at LBA 160 (was LBA 100)" in out
    assert "Partition table after repair: OK" in out
    assert _status(card)["ok"]


def test_fix_gpt_check_and_repair_an_image_file(tmp_path, capsys):
    import argparse

    from burner.gpt import build_header, parse_header

    card = str(tmp_path / "card.bin")
    _write_gpt_card(card, image_sectors=16384)  # backup already at the end
    with open(card, "r+b") as fh:            # the damaged primary
        fh.seek(512)
        hdr = parse_header(fh.read(512))
        fh.seek(512)
        fh.write(build_header(hdr, entry_lba=100))

    with pytest.raises(SystemExit) as exc:
        cli.cmd_fix_gpt(argparse.Namespace(device=card, check=True))
    assert exc.value.code == 1
    assert "DAMAGED" in capsys.readouterr().out

    cli.cmd_fix_gpt(argparse.Namespace(device=card, check=False))
    out = capsys.readouterr().out
    assert "repaired: rebuilt the primary GPT header" in out
    assert _status(card)["ok"]
    cli.cmd_fix_gpt(argparse.Namespace(device=card, check=True))  # now clean
