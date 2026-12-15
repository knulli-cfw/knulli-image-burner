import json
import os
import sys
import tempfile
import time

from burner.gui import (
    HOVER_DELAY_MS,
    MIN_WINDOW_HEIGHT,
    MIN_WINDOW_WIDTH,
    ConfirmActionDialog,
    ConfirmDialog,
    FlashWorker,
    MainWindow,
    PasswordDialog,
    build_command,
)
from burner.elevate import elevation_command, needs_elevation
from burner.devices import mounted_devices_for
from burner.models import SELECT

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

_app = None


def get_app():
    global _app
    if _app is None:
        from PySide6.QtWidgets import QApplication

        _app = QApplication()
    return _app


def test_build_command_file_target():
    cmd = build_command("/tmp/x.img.gz", "/tmp/target.bin", "rg40xx-v", True, 5)
    assert "--target-file" in cmd and "/tmp/target.bin" in cmd
    assert "--model" in cmd and "rg40xx-v" in cmd
    assert "--countdown" in cmd and "5" in cmd
    assert "--progress-json" in cmd
    assert "--no-verify" not in cmd


def test_build_command_device_target_generic():
    cmd = build_command("/tmp/x.img", "/dev/sdb", SELECT, False, 0)
    assert "--target" in cmd and "/dev/sdb" in cmd
    assert "--model" not in cmd
    assert "--no-verify" in cmd


def test_build_command_windows_device_and_cancel_file():
    """A Windows physical drive is a block device, not a file, and the GUI's
    Cancel button reaches it through a sentinel file."""
    device = r"\\.\PhysicalDrive4"
    cmd = build_command("C:\\images\\x.img.gz", device, "rg-cubexx", True, 0,
                         r"C:\tmp\cancel.txt")
    assert "--target" in cmd and device in cmd
    assert "--target-file" not in cmd
    assert "--cancel-file" in cmd and r"C:\tmp\cancel.txt" in cmd


def test_worker_cancel_file_is_written_on_interrupt():
    """Cancel is a sentinel file, not a signal, so it also reaches an elevated
    child that is not a child of the GUI at all."""
    import threading

    # Qt drops queued signal emissions when no QApplication exists yet, so the
    # app has to be up before the worker starts emitting.
    get_app()

    # The child traps Ctrl-C the way the real CLI does, so both the SIGINT the
    # GUI sends on Unix and the sentinel file Windows needs stop it.
    script = (
        "import os, sys, time\n"
        "cancel = sys.argv[1]\n"
        "print('PROGRESS W 1024 2048', flush=True)\n"
        "try:\n"
        "    for _ in range(200):\n"
        "        if os.path.exists(cancel):\n"
        "            print('stopped early', flush=True)\n"
        "            sys.exit(0)\n"
        "        time.sleep(0.05)\n"
        "except KeyboardInterrupt:\n"
        "    print('stopped early', flush=True)\n"
        "    sys.exit(0)\n"
        "print('ran to completion', flush=True)\n"
    )
    cancel = os.path.join(tempfile.gettempdir(), f"knulli-test-cancel-{os.getpid()}.txt")
    if os.path.exists(cancel):
        os.remove(cancel)

    worker = FlashWorker([sys.executable, "-c", script, cancel], elevate=False,
                         cancel_file=cancel)
    lines, done = [], []
    worker.log_line.connect(lines.append)
    worker.finished.connect(lambda ok, msg: done.append((ok, msg)))

    thread = threading.Thread(target=worker.run)
    thread.start()
    for _ in range(60):
        if worker.proc is not None:
            break
        time.sleep(0.05)
    worker.interrupt()
    thread.join(20000)
    # Signal slots fire through the GUI event loop; pump it so the queued
    # log_line/finished emissions land before the assertions run.
    get_app().processEvents()

    assert open(cancel, "r").read() == "cancel"
    os.remove(cancel)
    assert worker.cancelled
    assert done and done[0][0] is True
    assert "stopped early" in lines and "ran to completion" not in lines


def test_gui_window_smoke():
    app = get_app()
    fake_devices = [
        {"path": "/dev/sdz", "name": "sdz", "size": 32 * 1024**3, "removable": True},
        {"path": "/dev/sdy", "name": "sdy", "size": 4 * 1024**3, "removable": True},
    ]
    win = MainWindow(cache_dir="/nonexistent-cache", local_dirs=(), devices=fake_devices)
    # model list contains every branded catalog device plus generic select;
    # unbranded "Generic ..." boards are not offered as handsets
    slugs = {win.handset_combo.itemData(i) for i in range(win.handset_combo.count())}
    assert SELECT in slugs
    assert "rg-cubexx" in slugs
    assert "miyoo-flip" in slugs and "rp5" in slugs
    for hidden in ("r36s", "ps5000", "miniloong", "helegaly-action-pi"):
        assert hidden not in slugs, f"{hidden} should not be a device choice"
    assert win.device_combo.count() == 2
    win.device_combo.setCurrentIndex(0)
    info = win.device_info.text()
    assert "32.0 GB" in info and "16 GB" not in info
    win.device_combo.setCurrentIndex(1)
    assert "16 GB minimum" in win.device_info.text()
    app.processEvents()


def test_device_combo_hides_image_tokens_and_generic_boards():
    """Local image tokens are not handsets.

    Multi-device group builds (`trimui`, `tsp`), board-image tokens
    (`rk3566`), misspelled aliases and underscore variants of catalog slugs
    must not appear as device choices; they resolve to real devices through
    asset_covers() when the matching device is selected. A genuinely new
    per-device image (miyoo-a30) still shows up.
    """
    import json

    app = get_app()
    with tempfile.TemporaryDirectory() as tmp:
        cache = os.path.join(tmp, "cache")
        imgs = os.path.join(tmp, "imgs")
        os.makedirs(cache)
        os.makedirs(imgs)
        # deterministic: no network release list
        with open(os.path.join(cache, "releases.json"), "w") as fh:
            json.dump({"fetched_at": time.time(), "assets": []}, fh)
        for name in (
            "knulli-a133-trimui-devel-608f2ee-20261202.img.gz",
            "knulli-a133-tsp-devel-608f2ee-20261202.img.gz",
            "knulli-rk3568-rk3566-devel-608f2ee-20261202.img.gz",
            "knulli-t527-helegany-action-pi-beta-20260921.img.gz",
            "knulli-rk3128-powkiddy_a13-scarab-20260511.img.gz",
            "knulli-sunxi_r16-miyoo-a30-devel-763ccce-20261027.img.gz",
        ):
            open(os.path.join(imgs, name), "wb").write(b"x")
        win = MainWindow(cache_dir=cache, local_dirs=(imgs,),
                         devices=[], auto_poll=False)
        slugs = [win.handset_combo.itemData(i)
                 for i in range(win.handset_combo.count())]

        for token in ("trimui", "tsp", "rk3566", "helegany-action-pi"):
            assert token not in slugs, f"image token {token!r} listed as a device"
        # the underscore variant normalises onto the catalog slug: one entry
        assert slugs.count("powkiddy-a13") == 1
        # a real device absent from the catalog is still offered
        assert "miyoo-a30" in slugs

        # the group image resolves under its real devices, not under a token
        win.handset_combo.setCurrentIndex(win.handset_combo.findData("trimui-brick"))
        names = [win.version_combo.itemData(i)["name"]
                 for i in range(win.version_combo.count())]
        assert "knulli-a133-trimui-devel-608f2ee-20261202.img.gz" in names


def test_device_without_image_disables_flash(tmp_path):
    """A catalog device knulli publishes no image for (e.g. the ATM7039 RG35XX)
    shows a 'No image available' placeholder, an N/A summary with its real
    architecture, and a disabled Flash button even with a target card picked."""
    app = get_app()
    cache = os.path.join(str(tmp_path), "cache")
    os.makedirs(cache)
    with open(os.path.join(cache, "releases.json"), "w") as fh:
        json.dump({"fetched_at": time.time(), "assets": []}, fh)
    win = MainWindow(cache_dir=cache, local_dirs=(), devices=[
        {"path": "/dev/sdz", "name": "sdz", "size": 32 * 1024**3, "removable": True},
    ], auto_poll=False)

    idx = win.handset_combo.findData("rg35xx")
    assert idx >= 0, "RG35XX (ATM7039) missing from device list"
    win.handset_combo.setCurrentIndex(idx)

    # the image selector says so explicitly instead of being silently empty
    assert win.version_combo.count() == 1
    assert win.version_combo.itemText(0) == "No image available"
    assert win.version_combo.currentData() is None

    # the summary still describes the hardware, with N/A where an image would be
    summary = win.summary_label.text()
    assert "Actions ATM7039" in summary
    assert "File: N/A" in summary and "Release: N/A" in summary

    # a target card alone must not enable Flash
    win.device_combo.setCurrentIndex(0)
    assert not win.flash_button.isEnabled()

    # switching to a device that does have an image re-enables it
    imgs = os.path.join(str(tmp_path), "imgs")
    os.makedirs(imgs)
    with open(os.path.join(imgs, "knulli-h700-rg35xx-h-scarab-20260511.img.gz"), "wb") as fh:
        fh.write(b"x")
    win.local_dirs = (imgs,)
    win.refresh_images()
    win.handset_combo.setCurrentIndex(win.handset_combo.findData("rg35xx-h"))
    assert win.version_combo.currentData() is not None
    assert win.flash_button.isEnabled()


def test_confirm_dialog_cancel():
    app = get_app()
    device = {"path": "/dev/sdb", "name": "sdb", "size": 32 * 1024**3, "removable": True}
    dialog = ConfirmDialog("knulli.img.gz", device, "rg35xx-h", True, 10)
    assert dialog.layout() is not None
    assert dialog.now_button and dialog.cancel_button
    dialog.cancel()
    assert dialog.cancelled
    assert not dialog.isVisible()


def test_password_dialog_has_widgets():
    from PySide6.QtWidgets import QLineEdit, QPushButton

    app = get_app()
    pd = PasswordDialog("/dev/sdh")
    assert pd.layout() is not None
    assert isinstance(pd.field, QLineEdit)
    assert len(pd.findChildren(QPushButton)) == 2
    pd.field.setText("secret")
    pd._accept()
    assert pd.password == "secret"


def test_worker_flashes_file_target():
    """Full worker path against a plain file target (no elevation needed)."""
    import hashlib
    import os
    import tempfile

    app = get_app()
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "src.img")
        dst = os.path.join(tmp, "dst.bin")
        data = b"knulli test payload" * 4096
        with open(src, "wb") as fh:
            fh.write(data)
        cmd = build_command(src, dst, SELECT, True, 0)
        worker = FlashWorker(cmd, elevate=False)
        results = []
        lines = []
        worker.progress.connect(lambda d, t: results.append((d, t)))
        worker.log_line.connect(lines.append)
        ok_holder = []
        worker.finished.connect(lambda ok, msg: ok_holder.append(ok))
        worker.run()  # synchronous for the test
        assert ok_holder and ok_holder[0] is True
        assert open(dst, "rb").read() == data
        # progress is reported in KiB (>> 10) to avoid 32-bit overflow
        assert results and results[-1][0] == len(data) >> 10


def test_cancel_during_countdown_writes_nothing():
    import tempfile

    get_app()
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "src.img")
        dst = os.path.join(tmp, "dst.bin")
        with open(src, "wb") as fh:
            fh.write(os.urandom(1024 * 1024))
        cmd = build_command(src, dst, SELECT, False, 3)
        worker = FlashWorker(cmd, elevate=False)

        def on_phase(phase):
            if phase == "countdown":
                worker.interrupt()

        worker.phase.connect(on_phase)
        ok = []
        worker.finished.connect(lambda o, m: ok.append((o, m)))
        worker.run()
        assert ok and ok[0][0] is True  # clean cancel, not a failure
        assert worker.cancelled
        assert not os.path.exists(dst)


def test_cancel_skips_verification_but_write_is_complete():
    import tempfile

    get_app()
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "src.img")
        dst = os.path.join(tmp, "dst.bin")
        data = os.urandom(64 * 1024 * 1024)
        with open(src, "wb") as fh:
            fh.write(data)
        cmd = build_command(src, dst, SELECT, True, 0)
        worker = FlashWorker(cmd, elevate=False)
        lines = []
        worker.log_line.connect(lines.append)

        def on_phase(phase):
            if phase == "verifying":
                worker.interrupt()

        worker.phase.connect(on_phase)
        ok = []
        worker.finished.connect(lambda o, m: ok.append((o, m)))
        worker.run()
        assert ok and ok[0][0] is True, f"expected success after verify skip: {ok}"
        assert worker.cancelled
        assert open(dst, "rb").read() == data
        assert any("Verification cancelled" in line for line in lines)


def flashable_window(tmp_path, **kwargs):
    """A MainWindow with one universal H700 image on disk and an H700 handset
    selected, so picking a target card enables Flash. Polling/toggle tests only
    exercise the target side but Flash now requires an image too."""
    cache = os.path.join(str(tmp_path), "cache")
    imgs = os.path.join(str(tmp_path), "imgs")
    os.makedirs(cache, exist_ok=True)
    os.makedirs(imgs, exist_ok=True)
    # deterministic: no network release list
    with open(os.path.join(cache, "releases.json"), "w") as fh:
        json.dump({"fetched_at": time.time(), "assets": []}, fh)
    with open(os.path.join(imgs, "knulli-h700-devel-608f2ee-20261201.img.gz"), "wb") as fh:
        fh.write(b"x")
    win = MainWindow(cache_dir=cache, local_dirs=(imgs,), **kwargs)
    idx = win.handset_combo.findData("rg35xx-h")
    assert idx >= 0
    win.handset_combo.setCurrentIndex(idx)
    return win


def settle_scans(win, timeout=10.0):
    """Block until no background device scan is in flight and every result
    emitted so far has been applied.

    The scan thread is real and its result lands through the Qt event loop,
    so tests that trigger _request_scan()/the Rescan button must drain it
    instead of asserting immediately."""
    app = get_app()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        worker = win._scan_worker
        if worker is not None and worker.isRunning():
            worker.wait(int(max(0, (deadline - time.monotonic()) * 1000)))
        app.processEvents()
        worker = win._scan_worker
        if worker is None or not worker.isRunning():
            app.processEvents()   # drain anything the handler re-queued
            worker = win._scan_worker
            if worker is None or not worker.isRunning():
                return
    raise AssertionError("background device scan did not settle")


def wait_for(predicate, timeout=5.0):
    """Poll `predicate` until true. A QThread is "running" as soon as
    start() returns, but entering run() takes a beat — assertions about
    what the worker did must wait for it, not assume it."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return bool(predicate())


def test_poll_detects_swap_same_path(tmp_path):
    app = get_app()
    state = {"devices": [
        {"path": "/dev/sdh", "name": "sdh", "size": 64 * 1024**3, "removable": True},
    ]}
    win = flashable_window(tmp_path, device_scanner=lambda: list(state["devices"]),
                           auto_poll=False)
    win.device_combo.setCurrentIndex(0)
    assert win.flash_button.isEnabled()
    assert "64.0 GB" in win.device_info.text()

    # Swap the 64 GB card for a 32 GB one in the same slot.
    state["devices"] = [
        {"path": "/dev/sdh", "name": "sdh", "size": 32 * 1024**3, "removable": True},
    ]
    win.poll_devices()
    assert not win.flash_button.isEnabled()
    assert win.device_combo.currentIndex() < 0
    assert "changed" in win.log.toPlainText()
    # user re-selects the new card -> flash re-enabled, size updated
    win.device_combo.setCurrentIndex(0)
    assert win.flash_button.isEnabled()
    assert "32.0 GB" in win.device_info.text()


def test_poll_detects_card_removed(tmp_path):
    app = get_app()
    state = {"devices": [
        {"path": "/dev/sdh", "name": "sdh", "size": 32 * 1024**3, "removable": True},
    ]}
    win = flashable_window(tmp_path, device_scanner=lambda: list(state["devices"]),
                           auto_poll=False)
    win.device_combo.setCurrentIndex(0)
    state["devices"] = []
    win.poll_devices()          # first miss: not yet conclusive
    win.poll_devices()          # second, confirmed miss
    assert win.device_combo.count() == 0
    assert not win.flash_button.isEnabled()
    assert "removed" in win.log.toPlainText()


def test_poll_ignores_a_single_transient_scan_failure(tmp_path):
    r"""Get-Disk/`diskutil` occasionally returns nothing for a poll. Reporting the
    card as "removed" on the first hiccup aborted a real flash, so one miss is
    tolerated."""
    app = get_app()
    card = {"path": "/dev/sdh", "name": "sdh", "size": 32 * 1024**3, "removable": True}
    state = {"devices": [card]}
    win = flashable_window(tmp_path, device_scanner=lambda: list(state["devices"]),
                           auto_poll=False)
    win.device_combo.setCurrentIndex(0)
    state["devices"] = []
    win.poll_devices()
    assert "removed" not in win.log.toPlainText()
    assert win.flash_button.isEnabled()
    state["devices"] = [card]
    win.poll_devices()
    assert win.device_combo.currentData() == "/dev/sdh"
    assert win._miss_counts.get("/dev/sdh") == 0


def test_poll_new_card_keeps_selection(tmp_path):
    app = get_app()
    state = {"devices": [
        {"path": "/dev/sdh", "name": "sdh", "size": 32 * 1024**3, "removable": True},
    ]}
    win = flashable_window(tmp_path, device_scanner=lambda: list(state["devices"]),
                           auto_poll=False)
    win.device_combo.setCurrentIndex(0)
    state["devices"].append(
        {"path": "/dev/sdi", "name": "sdi", "size": 64 * 1024**3, "removable": True}
    )
    win.poll_devices()
    assert win.device_combo.count() == 2
    assert win.device_combo.currentData() == "/dev/sdh"  # selection preserved
    assert win.flash_button.isEnabled()


def test_poll_aborts_mid_flash_on_removal():
    app = get_app()
    state = {"devices": [
        {"path": "/dev/sdh", "name": "sdh", "size": 32 * 1024**3, "removable": True},
    ]}
    win = MainWindow(cache_dir="/nonexistent-cache", local_dirs=(),
                     device_scanner=lambda: list(state["devices"]), auto_poll=False)
    win.device_combo.setCurrentIndex(0)

    class FakeWorker:
        def __init__(self):
            self.interrupted = False
        def interrupt(self):
            self.interrupted = True

    worker = FakeWorker()
    win._flashing = True
    win._worker = worker
    state["devices"] = []
    win.poll_devices()
    win.poll_devices()
    assert worker.interrupted
    assert "mid-flash" in win.log.toPlainText()


def test_background_scan_does_not_block_the_gui_thread():
    """The 3 s poll must not run the enumeration on the event loop: a slow
    scan (a powershell.exe start on Windows, N diskutil calls on macOS) used
    to freeze every click until it returned. _request_scan hands the work to
    a worker thread and returns immediately; the result is applied on the
    GUI thread once the scan lands."""
    import threading

    app = get_app()
    card = {"path": "/dev/sdh", "name": "sdh", "size": 32 * 1024**3, "removable": True}
    state = {"devices": [], "hold": False}
    release = threading.Event()
    scanned_on = []

    def scanner():
        scanned_on.append(threading.get_ident())
        if state["hold"]:
            release.wait(5)
        return list(state["devices"])

    win = MainWindow(cache_dir="/nonexistent-cache", local_dirs=(),
                     device_scanner=scanner, auto_poll=False, devices=[])
    state["devices"] = [card]
    state["hold"] = True
    win._request_scan("poll")
    # the scan is in flight and the event-loop thread returned immediately...
    assert win._scan_worker is not None and win._scan_worker.isRunning()
    # ...the worker entered the enumeration on its own thread...
    assert wait_for(lambda: len(scanned_on) == 2)
    assert scanned_on[-1] != threading.get_ident()
    release.set()
    settle_scans(win)
    # ...and the result lands on the GUI thread afterwards.
    assert win.device_combo.count() == 1
    assert win.devices[0]["path"] == "/dev/sdh"
    win.close()


def test_poll_ticks_never_pile_up():
    """While a scan is in flight, further poll ticks are dropped instead of
    spawning another enumeration child — powershell.exe starts are exactly
    the expensive thing this avoids. A dropped tick must also not re-run
    after the current scan lands (the next tick comes in 3 s anyway)."""
    import threading

    app = get_app()
    card = {"path": "/dev/sdh", "name": "sdh", "size": 32 * 1024**3, "removable": True}
    state = {"hold": False}
    calls = []
    release = threading.Event()

    def scanner():
        calls.append(threading.get_ident())
        if state["hold"]:
            release.wait(5)
        return [card]

    win = MainWindow(cache_dir="/nonexistent-cache", local_dirs=(),
                     device_scanner=scanner, auto_poll=False, devices=[])
    assert len(calls) == 1                    # the constructor scanned once
    state["hold"] = True
    win._request_scan("poll")
    assert wait_for(lambda: len(calls) == 2)  # worker entered the scanner
    win._request_scan("poll")                 # ticks while the scan is in flight
    win._request_scan("poll")
    release.set()
    settle_scans(win)
    assert len(calls) == 2                    # dropped, not piled up or re-run
    assert win.device_combo.count() == 1
    win.close()


def test_rescan_during_an_in_flight_scan_is_not_dropped():
    """A Rescan click while the poll scan runs is remembered and re-run as
    soon as the current scan lands — an explicit request is never silently
    dropped."""
    import threading

    app = get_app()
    card1 = {"path": "/dev/sdh", "name": "sdh", "size": 32 * 1024**3, "removable": True}
    card2 = {"path": "/dev/sdi", "name": "sdi", "size": 64 * 1024**3, "removable": True}
    state = {"devices": [card1], "hold": False}
    calls = []
    release = threading.Event()

    def scanner():
        calls.append(threading.get_ident())
        if state["hold"]:
            release.wait(5)
        return list(state["devices"])

    win = MainWindow(cache_dir="/nonexistent-cache", local_dirs=(),
                     device_scanner=scanner, auto_poll=False, devices=[])
    # __init__ scanned once synchronously: card1 is listed
    assert win.device_combo.count() == 1
    state["devices"] = [card1, card2]
    state["hold"] = True
    win._request_scan("poll")        # in flight, held on release
    win._request_scan("refresh")    # user clicks Rescan -> pending
    assert win._scan_pending == "refresh"
    release.set()
    settle_scans(win)
    # the pending refresh re-ran once the poll scan landed
    assert len(calls) == 3          # __init__ + poll + pending refresh
    assert win.device_combo.count() == 2
    win.close()


def test_selecting_a_target_uses_the_scan_mount_cache(monkeypatch):
    """The unmount button state comes from the last background scan: selecting
    a target card must not spawn a mounted-volume query of its own (a second
    PowerShell start on Windows was half of the reported selection lag)."""
    from burner import gui

    app = get_app()
    card = {"path": "/dev/sdh", "name": "sdh", "size": 32 * 1024**3, "removable": True}
    mount_calls = []

    def mounts_for(path):
        mount_calls.append(path)
        return [(path + "1", "/mnt/card")]

    monkeypatch.setattr(gui, "mounted_devices_for", mounts_for)
    win = MainWindow(cache_dir="/nonexistent-cache", local_dirs=(),
                     device_scanner=lambda: [card], auto_poll=False, devices=[])
    # Cold cache: the constructor's initial list already probed the mounts
    # (the first item is auto-selected, so update_device_info ran).
    assert mount_calls == ["/dev/sdh"]
    win._request_scan("poll")
    settle_scans(win)
    # The scan folded the mount state into its own pass...
    assert mount_calls == ["/dev/sdh", "/dev/sdh"]
    # ...and picking a target reads the cache: no query of its own.
    win.device_combo.setCurrentIndex(-1)
    win.device_combo.setCurrentIndex(0)
    assert mount_calls == ["/dev/sdh", "/dev/sdh"]
    assert win.unmount_button.isEnabled()
    assert "sdh" in win.device_info.text()
    win.close()


def test_rescan_button_scans_in_background():
    """The Rescan button goes through the worker too: the click must not
    freeze the window for the duration of the enumeration."""
    app = get_app()
    card1 = {"path": "/dev/sdh", "name": "sdh", "size": 32 * 1024**3, "removable": True}
    card2 = {"path": "/dev/sdi", "name": "sdi", "size": 64 * 1024**3, "removable": True}
    state = {"devices": [card1]}
    win = MainWindow(cache_dir="/nonexistent-cache", local_dirs=(),
                     device_scanner=lambda: list(state["devices"]),
                     auto_poll=False, devices=[])
    assert win.device_combo.count() == 1
    state["devices"].append(card2)
    win.refresh_devices_button.click()
    settle_scans(win)
    assert win.device_combo.count() == 2
    win.close()


def test_poll_timer_runs_the_scan_in_background():
    """The 3 s timer is wired to the background path, not to a synchronous
    scan on the event loop."""
    import threading

    from PySide6.QtTest import QTest

    app = get_app()
    scanned_on = []

    def scanner():
        scanned_on.append(threading.get_ident())
        return []

    win = MainWindow(cache_dir="/nonexistent-cache", local_dirs=(),
                     device_scanner=scanner, auto_poll=True, devices=[])
    try:
        assert win.poll_timer.interval() == 3000
        win.poll_timer.setInterval(10)   # fire ticks without waiting 3 s
        win.poll_timer.start()
        QTest.qWait(200)
        settle_scans(win)
    finally:
        win.poll_timer.stop()
        win.close()
    # the constructor scanned on the GUI thread; the timer ticks did not
    assert scanned_on and scanned_on[0] == threading.get_ident()
    assert any(t != threading.get_ident() for t in scanned_on)


def test_production_scanner_defers_the_size_filter_to_the_toggle(monkeypatch):
    """The production scanner must not pre-filter large drives: the 'All
    drives' checkbox is what applies the 256 GB cap. (list_devices() used to
    filter internally with show_all=False, which made the toggle a no-op.)"""
    from burner import gui

    app = get_app()
    captured = {}

    def fake_list_devices(show_all=False, with_mounts=False):
        captured["show_all"] = show_all
        captured["with_mounts"] = with_mounts
        return []

    monkeypatch.setattr(gui, "list_devices", fake_list_devices)
    win = gui.MainWindow(cache_dir="/nonexistent-cache", local_dirs=())
    try:
        assert captured.get("show_all") is True     # raw enumeration...
        assert captured.get("with_mounts") is True  # ...mounts folded in
    finally:
        win.poll_timer.stop()
        settle_scans(win)
        win.close()


def test_worker_pipes_password_to_sudo(monkeypatch):
    app = get_app()
    import tempfile

    # Exercise the Unix sudo -S path explicitly so the test does not raise a
    # real UAC prompt on Windows.
    monkeypatch.setattr(os, "name", "posix")
    with tempfile.TemporaryDirectory() as tmp:
        # A Python stand-in for sudo so the stdin piping is exercised on
        # Windows as well as on Unix.
        fake = os.path.join(tmp, "fakesudo.py")
        with open(fake, "w") as fh:
            fh.write("import sys\nprint(sys.stdin.read())\n")

        from burner import gui

        orig = gui.elevation_command
        gui.elevation_command = lambda cmd, prefer_password=True: [sys.executable, fake, "-S", "-p", ""]
        try:
            worker = gui.FlashWorker(["knulli-burner", "flash"], elevate=True, password="hunter2")
            lines, ok = [], []
            worker.log_line.connect(lines.append)
            worker.finished.connect(lambda o, m: ok.append(o))
            worker.run()
        finally:
            gui.elevation_command = orig
        assert ok and ok[0] is True
        assert any("hunter2" in line for line in lines)


def test_elevation_wrapping():
    import shutil
    import sys

    cmd = ["python3", "-m", "burner.cli", "flash", "--image", "x.img", "--target", "/dev/sdb"]
    if sys.platform.startswith("linux"):
        if shutil.which("sudo"):
            ec = elevation_command(cmd)
            assert ec[:3] == ["sudo", "-S", "-p"]
        else:
            assert elevation_command(cmd)[0] == "pkexec"
    elif sys.platform == "darwin":
        if shutil.which("sudo"):
            assert elevation_command(cmd)[:3] == ["sudo", "-S", "-p"]
            joined = " ".join(elevation_command(cmd, prefer_password=False))
            assert "administrator privileges" in joined
        else:
            joined = " ".join(elevation_command(cmd, prefer_password=False))
            assert "administrator privileges" in joined
    else:
        joined = " ".join(elevation_command(cmd))
        assert "RunAs" in joined
    assert needs_elevation("/dev/sdb") is True
    assert needs_elevation("/tmp/test.bin") is False


def test_mount_scoping():
    import os
    import tempfile

    with tempfile.NamedTemporaryFile("w", suffix=".mounts", delete=False) as fh:
        fh.write("/dev/sdb1 /mnt/card ext4 rw 0 0\n/dev/sdc1 /mnt/other ext4 rw 0 0\n")
        path = fh.name
    try:
        targets = mounted_devices_for("/dev/sdb", mounts_path=path)
        assert targets == [("/dev/sdb1", "/mnt/card")]
        # other USB devices are never touched
        assert mounted_devices_for("/dev/sdd", mounts_path=path) == []
    finally:
        os.unlink(path)


def test_show_all_toggle_filters_large_drives():
    fake = [
        {"path": "/dev/disk15", "name": "Built In SDXC Reader",
         "size": 58_300_000_000, "removable": True},
        {"path": "/dev/disk7", "name": "WD_BLACK SN850X HS 4000GB",
         "size": 3_600_000_000_000, "removable": True},
    ]
    win = MainWindow(cache_dir="/nonexistent-cache", local_dirs=(),
                     device_scanner=lambda: list(fake), auto_poll=False)
    assert [d["path"] for d in win.devices] == ["/dev/disk15"]
    assert win.device_combo.count() == 1
    win.show_all_check.setChecked(True)   # the toggle triggers a background rescan
    win.refresh_devices()                 # the synchronous primitive still works too
    assert [d["path"] for d in win.devices] == ["/dev/disk15", "/dev/disk7"]
    assert win.device_combo.count() == 2
    settle_scans(win)   # the toggle's own scan lands; no thread is left behind
    assert [d["path"] for d in win.devices] == ["/dev/disk15", "/dev/disk7"]
    win.close()


def test_confirm_dialog_countdown_ticks_one_second_per_tick():
    """Guard against the PySide6 `QTimer.interval` property quirk that made
    the confirmation dialog drain its countdown in ~100ms."""
    from PySide6.QtTest import QTest

    get_app()
    dlg = ConfirmDialog("knulli-h700-universal.img.gz",
                        {"path": "/dev/disk15", "name": "Built In SDXC Reader",
                         "size": 62599987200},
                        "rg40xx-h", True, 10)
    QTest.qWait(2500)
    assert 7 <= dlg.remaining <= 9, f"countdown drained too fast ({10 - dlg.remaining} ticks in 2.5s)"
    QTest.qWait(2500)
    assert 4 <= dlg.remaining <= 7
    dlg.cancel()
    assert dlg.cancelled


def test_status_banner_percentage_and_no_countdown_spin():
    app = get_app()
    win = MainWindow(cache_dir="/nonexistent-cache", local_dirs=(), devices=[])
    assert win.status_label.text() == "Ready"
    assert not hasattr(win, "countdown_spin")
    win._on_phase("flashing")
    assert win.status_label.text() == "Flashing image…"
    win._on_progress(1_000_000, 2_000_000)  # KiB
    assert "50%" in win.progress_label.text()
    win._on_finished(True, "exit code 0")
    assert win.status_label.text() == "Done ✓"
    win._on_phase("downloading")
    assert win.status_label.text() == "Downloading image…"


def test_worker_parses_download_and_stage_lines():
    app = get_app()
    script = (
        "import sys\n"
        "for line in ['Downloading knulli.img.gz', 'PROGRESS D 512 1024', "
        "'Decompressing 2.1 GB gz into cache ...', 'PROGRESS U 512 1024', "
        "'Flashed 1024', 'PHASE FLUSHING', 'PROGRESS V 1024 1024', "
        "'Pinned boot partition', 'Done.']:\n"
        "    print(line)\n"
    )
    worker = FlashWorker([sys.executable, "-c", script], elevate=False)
    phases = []
    progress = []
    worker.phase.connect(phases.append)
    worker.progress.connect(progress.append)
    worker.run()
    assert "downloading" in phases
    assert "decompressing" in phases
    assert "written" in phases
    assert "flushing" in phases
    assert "verifying" in phases
    assert "pinning" in phases
    assert phases[-1] == "done"


def test_device_and_version_selection_flow():
    import json
    import os
    import tempfile
    import time

    app = get_app()
    with tempfile.TemporaryDirectory() as tmp:
        cache = os.path.join(tmp, "cache")
        imgs = os.path.join(tmp, "imgs")
        os.makedirs(cache)
        os.makedirs(imgs)
        # Seed the release-list cache so the test is deterministic and does
        # not touch the network (GitHub 403s would otherwise flake it).
        releases = {"fetched_at": time.time(), "assets": [
            {
                "name": "knulli-rk3568-miyoo-flip-scarab-20260510.img.gz",
                "url": "https://example.invalid/mf.img.gz",
                "size": 1_234_567_890,
                "release": "20260510",
                "chip": "rk3568",
                "device": "miyoo-flip",
                "universal": False,
                "codename": "scarab",
                "date": "20260510",
                "sidecar": None,
            },
        ]}
        with open(os.path.join(cache, "releases.json"), "w") as fh:
            json.dump(releases, fh)
        for name in (
            "knulli-h700-rg-cubexx-scarab-20260511.img",
            "knulli-h700-devel-608f2ee-20261201.img",
        ):
            open(os.path.join(imgs, name), "wb").write(b"x")
        win = MainWindow(cache_dir=cache, local_dirs=(imgs,),
                         devices=[], auto_poll=False)

        idx = win.handset_combo.findData("rg-cubexx")
        assert idx >= 0, "Anbernic RG CubeXX missing from device list"
        win.handset_combo.setCurrentIndex(idx)

        names = [win.version_combo.itemData(i)["name"]
                 for i in range(win.version_combo.count())]
        assert "knulli-h700-rg-cubexx-scarab-20260511.img" in names
        assert "knulli-h700-devel-608f2ee-20261201.img" in names

        # newest first: the 20261201 dev-preview universal image is on top
        top = win.version_combo.itemData(0)
        assert top["name"] == "knulli-h700-devel-608f2ee-20261201.img"
        assert "Dev Preview (Internal)" in win.version_combo.itemText(0)

        # the board chosen above is the pin for the universal H700 image: there
        # is no second model selector
        assert not hasattr(win, "model_combo")
        assert win._pin_model(top) == "rg-cubexx"
        assert "Allwinner H700" in win.summary_label.text()
        assert "knulli-h700-devel-608f2ee-20261201.img" in win.summary_label.text()
        assert "rg-cubexx" in win._tip_text  # the pin is in the hover tooltip

        # a device-specific scarab image already carries its model: no pin
        spec = next(i for i in range(win.version_combo.count())
                    if win.version_combo.itemData(i)["name"]
                    == "knulli-h700-rg-cubexx-scarab-20260511.img")
        win.version_combo.setCurrentIndex(spec)
        assert win._pin_model(win.version_combo.currentData()) == SELECT
        assert "Pinned board model" not in win._tip_text

        # a non-H700 device gets its cached releases listed with the right SoC
        miyoo = win.handset_combo.findData("miyoo-flip")
        win.handset_combo.setCurrentIndex(miyoo)
        assert win.version_combo.count() > 0
        assert "Rockchip RK3568" in win.summary_label.text()
        assert win._pin_model(win.version_combo.currentData()) == SELECT

        # the generic entry still offers the unpinned universal H700 image
        generic = win.handset_combo.findData(SELECT)
        assert generic >= 0
        win.handset_combo.setCurrentIndex(generic)
        assert "onboard switcher" in win.handset_combo.currentText()
        assert win.version_combo.count() > 0
        assert win._pin_model(win.version_combo.currentData()) == SELECT


def test_abort_flash_requires_confirmation():
    from PySide6.QtWidgets import QDialog

    app = get_app()
    win = MainWindow(cache_dir="/nonexistent-cache", local_dirs=(), devices=[],
                     auto_poll=False)

    class FakeWorker:
        def __init__(self):
            self.interrupted = False

        def isRunning(self):
            return True

        def interrupt(self):
            self.interrupted = True

    worker = FakeWorker()
    win._worker = worker
    win._flashing = True
    win.phase = "flashing"
    win._done_bytes = 512 * 1024 * 1024

    import burner.gui as g
    real_exec = g.ConfirmActionDialog.exec
    try:
        # Declining the dialog must NOT interrupt the worker.
        g.ConfirmActionDialog.exec = lambda self: QDialog.Rejected
        win.on_cancel()
        assert not worker.interrupted
        assert "declined" in win.log.toPlainText()

        # Accepting aborts the flash.
        g.ConfirmActionDialog.exec = lambda self: QDialog.Accepted
        win.on_cancel()
    finally:
        g.ConfirmActionDialog.exec = real_exec
    assert worker.interrupted
    assert "partially written" in win.log.toPlainText()
    assert "512.0 MB" in win.log.toPlainText()


def test_window_cannot_be_shrunk_below_its_controls():
    from PySide6.QtCore import QSize

    app = get_app()
    win = MainWindow(cache_dir="/nonexistent-cache", local_dirs=(), devices=[],
                     auto_poll=False)
    floor = win.minimumSize()
    assert floor.width() >= MIN_WINDOW_WIDTH and floor.height() >= MIN_WINDOW_HEIGHT
    assert win.minimumSize() == QSize(floor.width(), floor.height())

    # Opening the log raises the floor so the window can never be squeezed
    # below what is actually on screen.
    win.open_details()
    assert win.minimumSize().height() > floor.height()


def test_window_bottom_hugs_the_details_row():
    """With the log collapsed the window must end right below the Details
    line — no dead stretch trailing the layout."""
    app = get_app()
    win = MainWindow(cache_dir="/nonexistent-cache", local_dirs=(), devices=[],
                     auto_poll=False)
    win.show()
    app.processEvents()
    bottom = win.details_toggle.geometry().bottom()
    gap = win.height() - bottom - 1
    assert gap <= 12, f"dead space below Details: {gap} px"


def test_closing_details_shrinks_the_window_back():
    """Expanding the log grows the window; collapsing it must shrink the
    window back to the floor instead of leaving dead space under Details."""
    app = get_app()
    win = MainWindow(cache_dir="/nonexistent-cache", local_dirs=(), devices=[],
                     auto_poll=False)
    win.show()
    app.processEvents()
    collapsed_h = win.height()

    win.open_details()          # expand: window grows to fit the log panel
    app.processEvents()
    assert win._details_open
    assert win.height() > collapsed_h, "expanding did not grow the window"
    expanded_h = win.height()

    win._toggle_details()       # collapse: back to the original height
    app.processEvents()
    assert not win._details_open
    assert win.height() <= collapsed_h + 2, (
        f"window stayed enlarged after closing details: {win.height()} > {collapsed_h}")
    bottom = win.details_toggle.geometry().bottom()
    assert win.height() - bottom - 1 <= 12, "dead space below Details after collapse"
    assert expanded_h > collapsed_h


def test_top_margin_matches_bottom_margin():
    """The badge rim sits as close to the top edge as the Details line sits
    to the bottom edge — the window is vertically symmetric."""
    from burner.gui import BADGE_SIZE, HEADER_HEIGHT

    app = get_app()
    win = MainWindow(cache_dir="/nonexistent-cache", local_dirs=(), devices=[],
                     auto_poll=False)
    win.show()
    app.processEvents()
    header = win.centralWidget().layout().itemAt(0).geometry()
    badge_top = header.y() + (HEADER_HEIGHT - BADGE_SIZE) // 2
    bottom = win.details_toggle.geometry().bottom()
    top_gap = badge_top
    bottom_gap = win.height() - bottom - 1
    assert abs(top_gap - bottom_gap) <= 3, (top_gap, bottom_gap)


def test_empty_progress_line_does_not_waste_a_row():
    app = get_app()
    win = MainWindow(cache_dir="/nonexistent-cache", local_dirs=(), devices=[],
                     auto_poll=False)
    assert win.progress_label.isHidden()
    win._on_progress(1_000_000, 2_000_000)
    assert not win.progress_label.isHidden() and "50%" in win.progress_label.text()
    win._set_progress_text("")
    assert win.progress_label.isHidden()


def test_logo_badge_is_shown_and_can_be_disabled():
    from PySide6.QtCore import QSize

    from burner.gui import BADGE_SIZE

    app = get_app()
    win = MainWindow(cache_dir="/nonexistent-cache", local_dirs=(), devices=[],
                     auto_poll=False)
    assert win.logo is not None, "knulli-logo.png should be picked up"
    pm = win.logo.pixmap()
    assert not pm.isNull()
    # The badge is a single painted canvas: the full circle with the mark
    # centred inside it.
    assert pm.size() == QSize(BADGE_SIZE, BADGE_SIZE)

    # The same logo doubles as the window/taskbar icon.
    assert not win.windowIcon().isNull(), "knulli-icon.png should be set as the window icon"

    plain = MainWindow(cache_dir="/nonexistent-cache", local_dirs=(), devices=[],
                       auto_poll=False, logo=False)
    assert plain.logo is None

    # a missing/typo'd path must not break the window
    broken = MainWindow(cache_dir="/nonexistent-cache", local_dirs=(), devices=[],
                        auto_poll=False, logo="/no/such/logo.png")
    assert broken.logo is None


def test_target_row_right_edge_lines_up_under_refresh():
    """The target row must end exactly where the board/image row does, so
    Rescan/Unmount sit flush under Refresh."""
    from burner.gui import (BOARD_COMBO_WIDTH, GHOST_BUTTON_WIDTH,
                            IMAGE_COMBO_WIDTH, ROW_SPACING,
                            TARGET_COMBO_WIDTH, UNMOUNT_BUTTON_WIDTH)

    app = get_app()
    win = MainWindow(cache_dir="/nonexistent-cache", local_dirs=(), devices=[],
                     auto_poll=False)
    board_row = (BOARD_COMBO_WIDTH + ROW_SPACING + IMAGE_COMBO_WIDTH
                 + ROW_SPACING + GHOST_BUTTON_WIDTH)
    target_row = (TARGET_COMBO_WIDTH + ROW_SPACING + GHOST_BUTTON_WIDTH
                  + ROW_SPACING + UNMOUNT_BUTTON_WIDTH)
    assert board_row == target_row, (board_row, target_row)
    # The combos only take their widths once the layout has actually run.
    win.show()
    app.processEvents()
    win.resize(win.minimumSize())
    app.processEvents()
    # Both rows span the same content width, so Rescan/Unmount sit flush under
    # Refresh on every platform. The combos absorb any slack — a wider font can
    # make the board combo's content hint exceed its minimum and widen the
    # window beyond the target row's natural width — so assert the alignment
    # (equal row totals, combo at least its minimum) rather than exact widths.
    img_row = (win.handset_combo.width() + ROW_SPACING + win.version_combo.width()
               + ROW_SPACING + win.refresh_images_button.width())
    dev_row = (win.device_combo.width() + ROW_SPACING + win.refresh_devices_button.width()
               + ROW_SPACING + win.unmount_button.width())
    assert img_row == dev_row, (img_row, dev_row)
    assert win.device_combo.width() >= TARGET_COMBO_WIDTH
    assert win.refresh_devices_button.width() == GHOST_BUTTON_WIDTH
    assert win.unmount_button.width() == UNMOUNT_BUTTON_WIDTH


def test_options_toggles_share_one_line_with_small_text(tmp_path):
    app = get_app()
    win = flashable_window(tmp_path, devices=[
        {"path": "/dev/sdz", "name": "sdz", "size": 32 * 1024**3, "removable": True},
    ], auto_poll=False)
    assert win.show_all_check.text() == "All drives"
    assert "256 GB" in win.show_all_check.toolTip()
    assert win.verify_box.text() == "Verify written data"
    assert win.verify_box.isChecked()
    # 10 px text and an explicit indicator, otherwise an unchecked box under a
    # stylesheet draws no square at all.
    for box in (win.show_all_check, win.verify_box):
        style = box.styleSheet()
        assert "font-size: 10px" in style, style
        assert "QCheckBox::indicator" in style, style
    # Flash and Cancel share the toggle row, pushed to the right edge
    assert win.flash_button.text() == "Flash"
    win.device_combo.setCurrentIndex(0)
    assert win.flash_button.isEnabled()
    assert not win.cancel_button.isEnabled()


def test_fields_and_buttons_all_share_one_height():
    from burner.gui import FIELD_HEIGHT

    app = get_app()
    win = MainWindow(cache_dir="/nonexistent-cache", local_dirs=(), devices=[],
                     auto_poll=False)
    for widget in (win.handset_combo, win.version_combo, win.device_combo,
                   win.refresh_images_button, win.refresh_devices_button,
                   win.unmount_button, win.flash_button, win.cancel_button):
        assert widget.height() == FIELD_HEIGHT, widget


def test_window_shrink_is_clamped_to_the_floor():
    """Even if the window manager ignores the minimum-size hint, the window
    resizes itself back up rather than letting controls overlap."""
    app = get_app()
    win = MainWindow(cache_dir="/nonexistent-cache", local_dirs=(), devices=[],
                     auto_poll=False)
    win.show()
    app.processEvents()
    floor = win.minimumSize()
    assert floor.width() >= MIN_WINDOW_WIDTH and floor.height() >= MIN_WINDOW_HEIGHT
    win.resize(floor.width() - 150, floor.height() - 150)
    app.processEvents()
    assert win.width() >= floor.width() and win.height() >= floor.height()
    win.close()


def test_dark_theme_is_applied_and_follows_the_palette():
    from PySide6.QtGui import QPalette

    from burner.gui import apply_theme, default_theme

    app = get_app()
    saved = app.palette()

    try:
        name = apply_theme(app, "dark")
        assert name == "dark"
        pal = app.palette()
        assert pal.color(QPalette.Window).lightness() < 60, pal.color(QPalette.Window).name()
        assert pal.color(QPalette.WindowText).lightness() > 180
        assert pal.color(QPalette.Highlight).name() == "#7a9a5a"  # knulli olive
        assert pal.color(QPalette.ColorGroup.Disabled,
                         QPalette.ColorRole.Text).lightness() < 160

        # every theme-driven widget style follows the applied palette
        win = MainWindow(cache_dir="/nonexistent-cache", local_dirs=(), devices=[],
                         auto_poll=False)
        dark_gray = win.summary_label.styleSheet()
        assert "#8e8f90" in dark_gray, dark_gray
        assert "background: #202124" in win._tip_style(), win._tip_style()
        win.close()

        apply_theme(app, "light")
        assert app.palette().color(QPalette.Window).lightness() > 200
        win = MainWindow(cache_dir="/nonexistent-cache", local_dirs=(), devices=[],
                         auto_poll=False)
        assert "#797979" in win.summary_label.styleSheet(), win.summary_label.styleSheet()
        win.close()

        # "system" leaves Qt's own palette alone (macOS/Windows behaviour)
        apply_theme(app, "system")
        assert app.palette().color(QPalette.Window).lightness() > 200

        # an environment override beats the platform default, and --theme wins
        # over it
        os.environ["KNULLI_BURNER_THEME"] = "light"
        assert apply_theme(app) == "light"
        assert apply_theme(app, "dark") == "dark"
        if sys.platform.startswith("linux"):
            assert default_theme() == "dark"
        del os.environ["KNULLI_BURNER_THEME"]
    finally:
        app.setPalette(saved)


def test_skip_verification_confirmation_message():
    app = get_app()
    dlg = ConfirmActionDialog("Skip verification?", "read-back skipped", "Skip verification")
    assert not dlg.accepted_action


def _seeded_window(tmp):
    """MainWindow with a deterministic, offline release cache and two local files."""
    import json
    import time

    cache = os.path.join(tmp, "cache")
    imgs = os.path.join(tmp, "imgs")
    os.makedirs(cache)
    os.makedirs(imgs)
    releases = {"fetched_at": time.time(), "assets": [
        {
            "name": "knulli-h700-rg-cubexx-scarab-20260511.img.gz",
            "url": "https://github.com/knulli-cfw/knulli-linux/releases/download/x/a.img.gz",
            "size": 1_800_000_000,
            "release": "20260511",
            "chip": "h700",
            "device": "rg-cubexx",
            "universal": False,
            "codename": "scarab",
            "date": "20260511",
            "sidecar": None,
        },
    ]}
    with open(os.path.join(cache, "releases.json"), "w") as fh:
        json.dump(releases, fh)
    open(os.path.join(imgs, "knulli-h700-devel-608f2ee-20261201.img"), "wb").write(b"x")
    return MainWindow(cache_dir=cache, local_dirs=(imgs,), devices=[], auto_poll=False)


def test_summary_is_three_lines_and_hides_the_download_path():
    app = get_app()
    with tempfile.TemporaryDirectory() as tmp:
        win = _seeded_window(tmp)
        win.show()
        app.processEvents()
        win.handset_combo.setCurrentIndex(win.handset_combo.findData("rg-cubexx"))

        lines = win.summary_label.text().splitlines()
        assert len(lines) == 3, lines
        assert lines[0].startswith("Architecture: Allwinner H700")
        assert lines[1].startswith("File: knulli-h700-devel-608f2ee-20261201.img")
        assert lines[2].startswith("Release: Devel")  # codename from the filename
        # The destination is no longer spelled out in the visible text.
        assert "downloads to" not in win.summary_label.text()
        assert tmp not in win.summary_label.text()

        # ...but it is available as a hover tooltip.
        assert "knulli-h700-devel-608f2ee-20261201.img" in win._tip_text
        win._show_hover_tip()
        assert win._hover_tip.isVisible()
        assert "Already on disk" in win._hover_tip.text()
        win._hide_hover_tip()
        assert not win._hover_tip.isVisible()

        # A release asset not yet on disk reports where it will be downloaded to.
        spec = next(i for i in range(win.version_combo.count())
                    if win.version_combo.itemData(i)["name"]
                    == "knulli-h700-rg-cubexx-scarab-20260511.img.gz")
        win.version_combo.setCurrentIndex(spec)
        assert "Release: Scarab" in win.summary_label.text()
        assert "2026-05-11" in win.summary_label.text()
        assert os.path.join(tmp, "cache") in win._tip_text
        assert "github.com" in win._tip_text


def test_summary_color_adapts_to_the_theme():
    from PySide6.QtGui import QColor, QPalette

    from burner.gui import adaptive_gray

    get_app()

    light = QPalette()
    light.setColor(QPalette.Window, QColor(245, 245, 245))
    light.setColor(QPalette.WindowText, QColor(20, 20, 20))
    light_gray = adaptive_gray(light)
    assert light_gray.red() == light_gray.green() == light_gray.blue()
    assert 90 <= light_gray.red() <= 160, light_gray.name()

    dark = QPalette()
    dark.setColor(QPalette.Window, QColor(30, 30, 30))
    dark.setColor(QPalette.WindowText, QColor(235, 235, 235))
    dark_gray = adaptive_gray(dark)
    # dark theme -> lighter text, light theme -> darker text
    assert dark_gray.red() > light_gray.red(), (dark_gray.name(), light_gray.name())


def test_hover_tip_appears_only_after_a_deliberate_hover():
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtTest import QTest

    app = get_app()
    with tempfile.TemporaryDirectory() as tmp:
        win = _seeded_window(tmp)
        win.handset_combo.setCurrentIndex(win.handset_combo.findData("rg-cubexx"))
        win.show()
        app.processEvents()

        # sendEvent runs the installed event filters; QObject.event() does not.
        QCoreApplication.sendEvent(win.summary_label, QEvent(QEvent.Type.Enter))
        app.processEvents()
        assert win._hover_timer.isActive()
        assert not win._hover_tip.isVisible(), "tooltip must not appear instantly"

        QTest.qWait(2 * HOVER_DELAY_MS)
        assert win._hover_tip.isVisible()
        # The overlay must stay inside the window: a top-level Tool window is
        # positioned by the compositor on Wayland and used to land outside.
        assert win._hover_tip.parent() is win.centralWidget()
        tip_geo = win._hover_tip.geometry()
        win_geo = win.geometry()
        assert tip_geo.x() >= 0 and tip_geo.y() >= 0
        assert tip_geo.right() <= win_geo.width(), (tip_geo, win_geo)
        assert tip_geo.bottom() <= win_geo.height(), (tip_geo, win_geo)

        QCoreApplication.sendEvent(win.summary_label, QEvent(QEvent.Type.Leave))
        app.processEvents()
        assert not win._hover_tip.isVisible()
        win.close()


def test_folder_button_persists_local_dir_across_sessions(monkeypatch):
    """The header folder picker writes settings.json; the next session starts
    with the same folder and finds images nested in its subdirectories."""
    import json as _json

    from PySide6.QtWidgets import QFileDialog

    app = get_app()
    with tempfile.TemporaryDirectory() as tmp:
        cache = os.path.join(tmp, "cache")
        imgs = os.path.join(tmp, "images")
        os.makedirs(os.path.join(imgs, "beta"))
        nested = os.path.join(imgs, "beta", "knulli-h700-beta-20261201.img.gz")
        with open(nested, "wb") as fh:
            fh.write(b"x")

        win = MainWindow(cache_dir=cache, local_dirs=(), devices=[], auto_poll=False)
        assert win.folder_button is not None
        monkeypatch.setattr(QFileDialog, "getExistingDirectory",
                            lambda *a, **k: imgs)
        win.folder_button.click()
        app.processEvents()

        with open(os.path.join(cache, "settings.json")) as fh:
            assert _json.load(fh)["local_dirs"] == [imgs]
        # the nested beta image is picked up by the recursive scan
        assert any(a["path"] == nested for a in win._assets)

        again = MainWindow(cache_dir=cache, local_dirs=(), devices=[], auto_poll=False)
        assert again.local_dirs == [imgs]


def test_website_button_opens_knulli_org(monkeypatch):
    from PySide6.QtCore import QUrl

    from burner.gui import WEB_SITE_URL, MainWindow

    app = get_app()
    win = MainWindow(cache_dir="/nonexistent-cache", local_dirs=(), devices=[],
                     auto_poll=False)
    assert win.website_button is not None
    captured = []
    monkeypatch.setattr("PySide6.QtGui.QDesktopServices.openUrl",
                        staticmethod(lambda url: captured.append(url)))
    win.website_button.click()
    app.processEvents()
    assert captured == [QUrl(WEB_SITE_URL)]


def test_summary_color_does_not_drift_when_refreshed():
    """Applying a stylesheet rewrites the label's own palette, so the gray must
    be derived from the window palette and stay stable across refreshes."""
    app = get_app()
    with tempfile.TemporaryDirectory() as tmp:
        win = _seeded_window(tmp)
        first = win.summary_label.styleSheet()
        for _ in range(5):
            win._update_summary()
        assert win.summary_label.styleSheet() == first, win.summary_label.styleSheet()


def test_details_panel_is_collapsible_and_closed_by_default():
    app = get_app()
    with tempfile.TemporaryDirectory() as tmp:
        win = _seeded_window(tmp)
        win.show()
        app.processEvents()
        assert not win._details_open
        assert win.log.isHidden()
        assert win.details_toggle.text() == "Details ▸"

        win._log("verification skipped by request")
        # the newest line is echoed in the header while the panel is shut
        assert "verification skipped by request" in win.details_hint.text()

        win._toggle_details()
        assert win._details_open and win.log.isVisible()
        assert win.details_toggle.text() == "Details ▾"
        assert win.details_hint.text() == ""

        win._toggle_details()
        assert win.log.isHidden()

        # A failure opens the panel automatically so the reason is visible.
        win._on_finished(False, "device busy")
        assert win._details_open and win.log.isVisible()
        assert "device busy" in win.log.toPlainText()
        win._hide_hover_tip()
        win.close()


def test_windows_worker_marks_the_child_as_already_elevated(monkeypatch, tmp_path):
    """The GUI starts the flash through the UAC prompt. The child is then already
    administrator, so it must not prompt a second time, and all three output
    files (child stdout, child stderr, wrapper stderr) are tailed."""
    import subprocess

    from burner import gui

    out = tmp_path / "out.txt"
    err = tmp_path / "err.txt"
    wrapper = tmp_path / "wrapper.txt"
    out.write_text("PROGRESS W 2048 4096\nDone.\n", encoding="utf-8")
    err.write_text("Access Denied\n", encoding="utf-8")

    captured = {}

    def fake_popen(cmd, env=None, elevate=True):
        captured["cmd"] = cmd
        captured["env"] = env
        captured["elevate"] = elevate
        return subprocess.Popen([sys.executable, "-c", "pass"]), \
            [str(out), str(err), str(wrapper)]

    monkeypatch.setattr(gui, "elevated_popen", fake_popen)
    monkeypatch.setattr(gui, "is_windows", lambda: True)
    worker = FlashWorker(
        build_command("x.img.gz", "\\\\.\\PhysicalDrive1", SELECT, True, 0),
        elevate=True,
    )
    worker.run()
    assert captured["env"] == {"KNULLI_BURNER_ELEVATED": "1"}
    assert captured["elevate"] is True
    assert "--target" in captured["cmd"]
    assert captured["cmd"][captured["cmd"].index("--target") + 1] == "\\\\.\\PhysicalDrive1"
