"""PySide6 GUI shell for the knulli image burner (M2).

Flow: pick image (local cache / knulli releases) -> pick target card (with
properties) -> choose model -> countdown + confirm -> flash with progress ->
verify (optional) -> patch boot partition. Device writes are executed in an
elevated child process; the GUI itself never needs root.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import time

from PySide6.QtCore import QEvent, QPoint, QThread, Signal, QTimer, Qt
from PySide6.QtGui import QColor, QPalette, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QApplication,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .devices import MAX_DEFAULT_SIZE, device_label, list_devices, mounted_devices_for
from .elevate import (
    elevated_popen,
    elevation_command,
    is_root,
    iter_child_output,
    needs_elevation,
    run_flash,
)
from .images import DEFAULT_CACHE_DIR, list_release_images, local_images, version_label
from .models import DEVICE_CATALOG, H700_DEVICES, SELECT, architecture
from .platform import is_linux, is_windows
from .cli import MIN_CARD_BYTES, human
from .rawio import is_block_device


def base_command(*subcmd):
    """Platform-aware base command for spawning CLI subcommands."""
    if getattr(sys, "frozen", False):
        return [sys.executable, *subcmd]
    return [sys.executable, "-m", "burner.cli", *subcmd]


def build_command(image, target, model, verify, countdown, cancel_file=None):
    """CLI invocation for the flash worker (file vs device aware)."""
    cmd = base_command("flash",
        "--image", image,
        "--target-file" if not is_block_device(target) else "--target",
        target,
        "--countdown", str(countdown),
        "--progress-json",
    )
    if cancel_file:
        cmd += ["--cancel-file", cancel_file]
    if model and model != SELECT:
        cmd += ["--model", model]
    if not verify:
        cmd.append("--no-verify")
    return cmd


# Seconds the confirmation dialog waits before the write starts.
CONFIRM_COUNTDOWN = 5

PHASE_LABELS = {
    "countdown": "Confirming — countdown",
    "downloading": "Downloading image…",
    "decompressing": "Preparing image…",
    "flashing": "Flashing image…",
    "written": "Write complete — verifying…",
    "verifying": "Verifying read-back…",
    "pinning": "Pinning board model…",
    "done": "Done",
}

# Seconds of deliberate hover before the download-location tooltip appears.
HOVER_DELAY_MS = 1500

# Smallest the window can be dragged to: the controls need this much room.
MIN_WINDOW_WIDTH = 560
MIN_WINDOW_HEIGHT = 420

# Brand banner across the top of the window. It is 2563x546 (4.7:1), so at the
# minimum window width it renders as a ~136 px strip.
BANNER_FILE = "knulli-banner.png"
BANNER_MAX_HEIGHT = 150

# Compositors like labwc carry no theme service for Qt, so on Linux there is
# nothing to inherit and the app has to pick its own palette. The accent is the
# olive/gold from the knulli banner.
DARK_THEME = {
    QPalette.ColorRole.Window: QColor(32, 33, 36),
    QPalette.ColorRole.WindowText: QColor(232, 233, 234),
    QPalette.ColorRole.Base: QColor(23, 24, 27),
    QPalette.ColorRole.AlternateBase: QColor(38, 39, 43),
    QPalette.ColorRole.Text: QColor(226, 227, 228),
    QPalette.ColorRole.Button: QColor(45, 46, 51),
    QPalette.ColorRole.ButtonText: QColor(232, 233, 234),
    QPalette.ColorRole.BrightText: QColor(240, 110, 90),
    QPalette.ColorRole.Link: QColor(140, 200, 255),
    QPalette.ColorRole.Highlight: QColor(122, 154, 90),      # knulli olive
    QPalette.ColorRole.HighlightedText: QColor(255, 255, 255),
    QPalette.ColorRole.ToolTipBase: QColor(23, 24, 27),
    QPalette.ColorRole.ToolTipText: QColor(226, 227, 228),
}

LIGHT_THEME = {
    QPalette.ColorRole.Window: QColor(245, 245, 245),
    QPalette.ColorRole.WindowText: QColor(20, 20, 20),
    QPalette.ColorRole.Base: QColor(255, 255, 255),
    QPalette.ColorRole.AlternateBase: QColor(240, 240, 240),
    QPalette.ColorRole.Text: QColor(30, 30, 30),
    QPalette.ColorRole.Button: QColor(235, 235, 235),
    QPalette.ColorRole.ButtonText: QColor(20, 20, 20),
    QPalette.ColorRole.Highlight: QColor(122, 154, 90),
    QPalette.ColorRole.ToolTipBase: QColor(255, 255, 255),
    QPalette.ColorRole.ToolTipText: QColor(30, 30, 30),
}

H700_SLUGS = {slug for slug, _label, _cls, _logo in H700_DEVICES}


def default_theme():
    """Linux has no desktop theme to inherit, so default to dark there; macOS
    and Windows already follow the OS dark/light setting through Qt."""
    if is_linux():
        return "dark"
    return "system"


def apply_theme(app, theme=None):
    """Set the palette on the QApplication *before* widgets are built, so every
    widget (and adaptive_gray) picks up the right tones."""
    name = theme or os.environ.get("KNULLI_BURNER_THEME") or default_theme()
    if name not in ("dark", "light"):
        return "system"  # leave Qt's own palette alone
    pal = app.palette()
    for role, colour in (DARK_THEME if name == "dark" else LIGHT_THEME).items():
        pal.setColor(role, colour)
    if name == "dark":
        muted = QColor(140, 142, 146)
        pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, muted)
        pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, muted)
    app.setPalette(pal)
    return name


def resource_path(name):
    """Find a bundled asset in the frozen binary or in the project root."""
    if getattr(sys, "frozen", False):
        base = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    else:
        base = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    path = os.path.join(base, name)
    if os.path.exists(path):
        return path
    # also try the current directory (running from elsewhere)
    return os.path.join(os.getcwd(), name)


def adaptive_gray(palette, weight=0.55):
    """Secondary-text gray that works on light *and* dark Qt themes.

    Blends the window background toward the text colour: on a light theme
    (white background, black text) this lands on a mid gray; on a dark theme it
    lands on a light gray. Hardcoding #444 would have been unreadable the
    moment the user's desktop went dark.

    Pass the *window's* palette, not the label's: applying a stylesheet with a
    colour rewrites that widget's own WindowText role, which would compound on
    every refresh.
    """
    bg = palette.color(QPalette.Window)
    fg = palette.color(QPalette.WindowText)

    def mix(a, b):
        return int(a * (1 - weight) + b * weight)

    return QColor(mix(bg.red(), fg.red()), mix(bg.green(), fg.green()),
                  mix(bg.blue(), fg.blue()))


def _format_date(value):
    """20260511 -> 2026-05-11; anything else is passed through."""
    if isinstance(value, str) and len(value) == 8 and value.isdigit():
        return f"{value[:4]}-{value[4:6]}-{value[6:]}"
    return value or ""


class ConfirmDialog(QDialog):
    """Shows target properties and a countdown before the write starts."""

    def __init__(self, image, device, model, verify, countdown=None):
        super().__init__()
        self.setWindowTitle("Confirm flash")
        self.cancelled = False
        countdown = CONFIRM_COUNTDOWN if countdown is None else countdown
        self.remaining = countdown

        layout = QVBoxLayout()
        layout.addWidget(QLabel(f"Image:   {image}"))
        layout.addWidget(QLabel(f"Target:  {device['path']} ({device['name']}, {human(device['size'])})"))
        layout.addWidget(QLabel(f"Model:   {model if model != SELECT else 'generic (no pin)'}"))
        layout.addWidget(QLabel(f"Verify:  {'yes' if verify else 'no'}"))
        if device["size"] < MIN_CARD_BYTES:
            layout.addWidget(QLabel("WARNING: smaller than the 16 GB minimum"))
        self.count_label = QLabel(
            f"Writing starts in {self.remaining}s — Cancel to abort"
            if countdown > 0 else "Ready — press Flash now to write"
        )
        layout.addWidget(self.count_label)
        buttons = QHBoxLayout()
        self.now_button = QPushButton("Flash now")
        self.cancel_button = QPushButton("Cancel")
        buttons.addWidget(self.now_button)
        buttons.addWidget(self.cancel_button)
        layout.addLayout(buttons)
        self.setLayout(layout)

        self.now_button.clicked.connect(self.accept)
        self.cancel_button.clicked.connect(self.cancel)

        if countdown > 0:
            # Use start(ms), not the `interval` property: in PySide6 6.12 the
            # property assignment does not reliably set the firing rate and the
            # timer drains the countdown in milliseconds.
            self.timer = QTimer(self)
            self.timer.timeout.connect(self._tick)
            self.timer.start(1000)

    def _tick(self):
        self.remaining -= 1
        if self.remaining <= 0:
            self.timer.stop()
            self.accept()
        else:
            self.count_label.setText(f"Writing starts in {self.remaining}s — Cancel to abort")

    def cancel(self):
        self.cancelled = True
        if hasattr(self, "timer"):
            self.timer.stop()
        self.reject()


class PasswordDialog(QDialog):
    """Ask for the sudo password when elevation is needed.

    sudo -S reads the password from stdin, so a GUI subprocess can supply it
    without a controlling terminal (pkexec cannot)."""

    def __init__(self, target):
        super().__init__()
        self.setWindowTitle("Privileges required")
        self.password = ""
        layout = QVBoxLayout()
        layout.addWidget(QLabel(
            f"Writing to {target} needs root privileges.\n"
            "Enter your password to authorize the write (it is not stored)."
        ))
        from PySide6.QtWidgets import QLineEdit

        self.field = QLineEdit()
        self.field.setEchoMode(QLineEdit.Password)
        layout.addWidget(self.field)
        buttons = QHBoxLayout()
        ok = QPushButton("Authorize")
        cancel = QPushButton("Cancel")
        buttons.addWidget(ok)
        buttons.addWidget(cancel)
        layout.addLayout(buttons)
        self.setLayout(layout)
        ok.clicked.connect(self._accept)
        cancel.clicked.connect(self.reject)

    def _accept(self):
        self.password = self.field.text()
        self.accept()


class ConfirmActionDialog(QDialog):
    """Confirm a destructive mid-operation action (abort flash / skip verify)."""

    def __init__(self, title, message, accept_label):
        super().__init__()
        self.setWindowTitle(title)
        self.accepted_action = False
        layout = QVBoxLayout()
        layout.addWidget(QLabel(message))
        row = QHBoxLayout()
        accept = QPushButton(accept_label)
        keep = QPushButton("Keep going")
        accept.clicked.connect(self._accept_action)
        keep.clicked.connect(self.reject)
        row.addWidget(accept)
        row.addWidget(keep)
        layout.addLayout(row)
        self.setLayout(layout)

    def _accept_action(self):
        self.accepted_action = True
        self.accept()


class FlashWorker(QThread):
    progress = Signal(int, int)
    log_line = Signal(str)
    phase = Signal(str)
    finished = Signal(bool, str)

    def __init__(self, cmd, elevate, password=None, cancel_file=None):
        super().__init__()
        self.cmd = cmd
        self.elevate = elevate
        self.password = password
        # Cancel is a sentinel file, not a signal: Windows cannot deliver Ctrl-C
        # to another process, and the elevated write is not a child of the GUI.
        self.cancel_file = cancel_file or os.path.join(
            tempfile.gettempdir(),
            f"knulli-burner-cancel-{os.getpid()}-{time.time_ns()}.txt",
        )
        self.proc = None
        self.cancelled = False

    def run(self):
        cmd = list(self.cmd)
        if "--progress-json" in cmd:
            cmd += ["--cancel-file", self.cancel_file]
        output_file = None
        try:
            if self.elevate and is_windows():
                # Start-Process -Verb RunAs shows the UAC prompt but detaches the
                # child's console; its stdout is tail-read from a redirect file
                # so the progress bar and phase labels still work. The child is
                # already administrator, so it is told not to prompt again.
                proc, output_file = elevated_popen(
                    cmd, env={"KNULLI_BURNER_ELEVATED": "1"}
                )
            else:
                cmd = elevation_command(cmd, prefer_password=bool(self.password)) if self.elevate else cmd
                use_stdin = bool(self.password) and "-S" in cmd
                from .elevate import child_env

                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, text=True,
                                        env=child_env(),
                                        stdin=subprocess.PIPE if use_stdin else None)
                if use_stdin:
                    try:
                        proc.stdin.write(self.password + "\n")
                        proc.stdin.close()
                    except OSError:
                        pass
        except OSError as exc:
            self.finished.emit(False, f"could not start flash: {exc}")
            return
        self.proc = proc
        for line in iter_child_output(proc, output_file):
            line = line.rstrip()
            if line.startswith("PROGRESS "):
                parts = line.split()
                # Qt signals/progress bars use a 32-bit signed int (max ~2.1e9).
                # A knulli image is ~6 GB (6e9 bytes) which overflows, so report
                # in KiB: even a 6 GB image is ~6e6 KiB, safely within range.
                kind = parts[1]
                if kind == "V":
                    self.phase.emit("verifying")
                elif kind == "D":
                    self.phase.emit("downloading")
                else:
                    self.phase.emit("flashing")
                self.progress.emit(int(parts[2]) >> 10, int(parts[3]) >> 10)
            elif line:
                if line.startswith("  starting in"):
                    self.phase.emit("countdown")
                elif line.startswith("Downloading"):
                    self.phase.emit("downloading")
                elif line.startswith("Decompressing"):
                    self.phase.emit("decompressing")
                elif line.startswith("Verifying"):
                    self.phase.emit("verifying")
                elif line.startswith("Flashed"):
                    self.phase.emit("written")
                elif line.startswith("Pinned"):
                    self.phase.emit("pinning")
                elif line.startswith("Done."):
                    self.phase.emit("done")
                self.log_line.emit(line)
        code = proc.wait()
        self.finished.emit(code == 0, f"exit code {code}")

    def interrupt(self):
        """Ask the child to stop. During verification this skips the read-back
        check but still applies the model pin; during the flash it stops the
        write (partial card, recoverable by re-flashing).

        A sentinel file is used rather than a signal: on Windows Ctrl-C cannot
        be delivered to another process, and when the write is elevated the
        actual flash runs in a UAC child that is not a child of this process at
        all.
        """
        self.cancelled = True
        if self.cancel_file:
            try:
                with open(self.cancel_file, "w") as fh:
                    fh.write("cancel")
            except OSError:
                pass
        if self.proc and self.proc.poll() is None and not is_windows():
            try:
                self.proc.send_signal(signal.SIGINT)
            except (ValueError, OSError):
                self.proc.terminate()


class MainWindow(QMainWindow):
    def __init__(self, cache_dir=DEFAULT_CACHE_DIR, local_dirs=(), devices=None,
                 auto_poll=True, device_scanner=None, banner=None):
        super().__init__()
        self.setWindowTitle("knulli image burner")
        self.cache_dir = cache_dir
        self.local_dirs = list(local_dirs)
        self._scanner = device_scanner or list_devices
        self.show_all_check = QCheckBox("Show external drives larger than 256 GB")
        self.devices = devices if devices is not None else self._scan_devices()
        self._scan_enabled = device_scanner is not None or devices is None
        self._flashing = False
        self._flash_target = None
        self._selected_signature = None
        self._worker = None
        self._done_bytes = 0
        # Consecutive polls in which a selected device has been missing; a single
        # miss is usually a transient enumeration failure, not a removed card.
        self._miss_counts = {}

        layout = QVBoxLayout()
        central = QWidget()
        central.setLayout(layout)
        self.setCentralWidget(central)

        layout.addWidget(QLabel("Device (manufacturer / model)"))
        self.handset_combo = QComboBox()
        self.refresh_images_button = QPushButton("Refresh release list")
        img_row = QHBoxLayout()
        img_row.addWidget(self.handset_combo)
        img_row.addWidget(self.refresh_images_button)
        layout.addLayout(img_row)

        layout.addWidget(QLabel("KNULLI version"))
        self.version_combo = QComboBox()
        layout.addWidget(self.version_combo)

        # Summary of the selection: SoC, the exact file that will be written and
        # the release it came from — three short lines, never one long one.
        # The download destination is deliberately not printed here; it shows up
        # as a floating tooltip after a deliberate hover.
        self.summary_label = QLabel("Select a device and version")
        self.summary_label.setWordWrap(True)
        self.summary_label.setStyleSheet(self._summary_style())
        layout.addWidget(self.summary_label)

        # Floating hover tooltip (frameless Tool window, so it floats over the UI
        # instead of being inline text).
        self._tip_text = ""
        self._hover_tip = QLabel()
        self._hover_tip.setWindowFlags(Qt.FramelessWindowHint | Qt.Tool)
        self._hover_tip.setWordWrap(True)
        self._hover_tip.hide()
        self._hover_timer = QTimer(self)
        self._hover_timer.setInterval(HOVER_DELAY_MS)
        self._hover_timer.setSingleShot(True)
        self._hover_timer.timeout.connect(self._show_hover_tip)
        self.summary_label.setMouseTracking(True)
        self.summary_label.installEventFilter(self)

        # Only the single (universal) H700 image needs a board model pinned, and
        # that model is the device chosen above — a second picker here would only
        # duplicate it and could disagree with the image being flashed.

        layout.addWidget(QLabel("Target card"))
        self.device_combo = QComboBox()
        self.refresh_devices_button = QPushButton("Rescan devices")
        dev_row = QHBoxLayout()
        dev_row.addWidget(self.device_combo)
        dev_row.addWidget(self.refresh_devices_button)
        dev_row.addWidget(self.show_all_check)
        layout.addLayout(dev_row)
        self.device_info = QLabel("no target selected")
        layout.addWidget(self.device_info)
        self.unmount_button = QPushButton("Unmount target partitions")
        self.unmount_button.setEnabled(False)
        layout.addWidget(self.unmount_button)

        self.verify_box = QCheckBox("Verify written data after flashing")
        self.verify_box.setChecked(True)
        layout.addWidget(self.verify_box)

        self.flash_button = QPushButton("Flash")
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setEnabled(False)
        action_row = QHBoxLayout()
        action_row.addWidget(self.flash_button)
        action_row.addWidget(self.cancel_button)
        layout.addLayout(action_row)

        # Stage banner + explicit percentage: macOS Qt styles render thin
        # progress bars with no text, so the stage and % live in labels.
        self.status_label = QLabel("Ready")
        self.status_label.setStyleSheet("font-size: 14px; font-weight: bold;")
        layout.addWidget(self.status_label)
        self.progress = QProgressBar()
        self.progress.setValue(0)
        layout.addWidget(self.progress)
        self.progress_label = QLabel("")
        # Only occupies a row when there is something to say; an empty label here
        # is what made the gap above the Details row look oversized.
        self.progress_label.setVisible(False)
        layout.addWidget(self.progress_label)
        # The log is detail, not headline: closed by default so the window stays
        # compact, with the newest line echoed in the toggle row so nothing is
        # lost while it is shut.
        self.details_toggle = QPushButton("Details ▸")
        self.details_toggle.setFlat(True)
        self.details_hint = QLabel("")
        self.details_hint.setStyleSheet(self._hint_style())
        details_row = QHBoxLayout()
        details_row.addWidget(self.details_toggle)
        details_row.addWidget(self.details_hint, 1)
        layout.addLayout(details_row)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setVisible(False)
        layout.addWidget(self.log)
        self._details_open = False
        self._last_log_line = ""
        self.details_toggle.clicked.connect(self._toggle_details)

        # Brand banner across the top: scaled to the width the controls already
        # need, so it never clips or forces the window wider. Missing file ->
        # no banner, no error.
        self._banner_source = None
        self.banner = None
        banner_path = resource_path(BANNER_FILE) if banner is None else banner
        if banner_path:
            pix = QPixmap(banner_path)
            if not pix.isNull():
                self._banner_source = pix
                self.banner = QLabel()
                self.banner.setPixmap(self._scaled_banner(layout.sizeHint().width()))
                layout.insertWidget(0, self.banner)

        self.refresh_images()
        self.refresh_devices()
        self._apply_minimum_size()

        self.refresh_images_button.clicked.connect(lambda: self.refresh_images(force=True))
        self.refresh_devices_button.clicked.connect(self.refresh_devices)
        self.show_all_check.stateChanged.connect(self.refresh_devices)
        self.handset_combo.currentIndexChanged.connect(self._populate_versions)
        self.version_combo.currentIndexChanged.connect(self._update_summary)
        self.device_combo.currentIndexChanged.connect(self.update_device_info)
        self.unmount_button.clicked.connect(self.on_unmount)
        self.flash_button.clicked.connect(self.on_flash)
        self.cancel_button.clicked.connect(lambda: self.on_cancel())

        # Poll the device list so a card swap/removal is detected live.
        if auto_poll and self._scan_enabled:
            self.poll_timer = QTimer(self)
            self.poll_timer.setInterval(3000)
            self.poll_timer.timeout.connect(self.poll_devices)
            self.poll_timer.start()

    # ------------------------------------------------------ display helpers
    def _summary_style(self):
        """Theme-aware styling for the three-line image summary."""
        return f"font-size: 13px; color: {adaptive_gray(self.palette()).name()};"

    def _tip_style(self):
        pal = self.palette()
        gray = adaptive_gray(pal)
        bg = pal.color(QPalette.Window)
        border = QColor(max(0, gray.red() - 40), max(0, gray.green() - 40),
                        max(0, gray.blue() - 40))
        return (
            f"font-size: 12px; color: {gray.name()}; padding: 8px 10px; "
            f"background: {bg.name()}; border: 1px solid {border.name()};"
        )

    def _hide_hover_tip(self):
        self._hover_timer.stop()
        if self._hover_tip.isVisible():
            self._hover_tip.hide()

    def _show_hover_tip(self):
        if not self._tip_text or not self.summary_label.isVisible():
            return
        tip = self._hover_tip
        tip.setText(self._tip_text)
        tip.setStyleSheet(self._tip_style())
        tip.adjustSize()
        # Anchor it just below the summary block, clamped to the screen.
        pos = self.summary_label.mapToGlobal(QPoint(0, self.summary_label.height() + 8))
        screen = self.screen() or QApplication.primaryScreen()
        geo = screen.availableGeometry()
        x = min(max(pos.x(), geo.left()), geo.right() - tip.width())
        y = min(max(pos.y(), geo.top()), geo.bottom() - tip.height())
        tip.move(x, y)
        tip.show()

    def eventFilter(self, target, event):
        if target is not self.summary_label:
            return False
        etype = event.type()
        if etype == QEvent.Type.Enter:
            if self._tip_text:
                self._hover_timer.start()
        elif etype in (QEvent.Type.Leave, QEvent.Type.MouseButtonPress):
            self._hide_hover_tip()
        elif etype == QEvent.Type.MouseMove and self._hover_tip.isVisible():
            # Keep the floating panel anchored while the pointer drifts.
            self._show_hover_tip()
        return False

    def _set_progress_text(self, text):
        self.progress_label.setText(text)
        self.progress_label.setVisible(bool(text))

    def show(self):
        super().show()
        # After the first show every widget has its real geometry, so this is
        # the most accurate reading of "the size the controls actually need".
        self._apply_minimum_size()

    def _content_width(self):
        layout = self.centralWidget().layout()
        margins = layout.contentsMargins()
        return max(1, self.centralWidget().width() - margins.left() - margins.right())

    def _scaled_banner(self, width):
        pix = self._banner_source
        width = max(1, int(width))
        height = int(width * pix.height() / pix.width())
        height = max(1, min(height, BANNER_MAX_HEIGHT))
        return pix.scaled(width, height, Qt.AspectRatioMode.KeepAspectRatio,
                         Qt.TransformationMode.SmoothTransformation)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.banner is not None and self._banner_source is not None:
            self.banner.setPixmap(self._scaled_banner(self._content_width()))

    def _apply_minimum_size(self):
        """Qt will shrink a window until widgets start clipping; the control
        stack's own height is the floor."""
        hint = self.centralWidget().layout().sizeHint()
        self.setMinimumSize(max(MIN_WINDOW_WIDTH, hint.width() + 24),
                            max(MIN_WINDOW_HEIGHT, hint.height() + 24))

    def _hint_style(self):
        return f"font-size: 12px; color: {adaptive_gray(self.palette()).name()};"

    def _toggle_details(self):
        self._details_open = not self._details_open
        self.log.setVisible(self._details_open)
        self.details_toggle.setText("Details ▾" if self._details_open else "Details ▸")
        self.details_hint.setText("" if self._details_open else self._last_log_line)
        # The floor grows with the log so the window can never be squeezed below
        # what is actually on screen.
        self._apply_minimum_size()

    def open_details(self):
        if not self._details_open:
            self._toggle_details()

    def _log(self, line):
        line = str(line).rstrip()
        if not line:
            return
        self.log.appendPlainText(line)
        self._last_log_line = line.splitlines()[0]
        if not self._details_open:
            text = self._last_log_line
            if len(text) > 64:
                text = text[:61] + "…"
            self.details_hint.setText(text)
            self._apply_minimum_size()

    def close(self):
        self._hide_hover_tip()
        super().close()

    # ---------------------------------------------------------------- data
    @staticmethod
    def _signature(d):
        return (d.get("path"), d.get("size"), d.get("name"))

    def _rebuild_combo(self):
        selected = self.device_combo.currentData()
        self.device_combo.clear()
        for d in self.devices:
            self.device_combo.addItem(
                f"{d['path']} — {device_label(d)} ({human(d['size'])})", d["path"]
            )
        if selected:
            idx = self.device_combo.findData(selected)
            if idx >= 0:
                self.device_combo.setCurrentIndex(idx)
        self.update_device_info()

    def refresh_images(self, force=False):
        """Collect all known assets and populate the device/version selectors.

        The GitHub release list comes from the on-disk cache unless `force`
        (the explicit "Refresh release list" button) is given.
        """
        self._assets = []
        for d in (self.cache_dir, *self.local_dirs):
            self._assets.extend(local_images(d))
        try:
            self._assets.extend(list_release_images(
                force=force,
                cache_path=os.path.join(self.cache_dir, "releases.json"),
            ))
        except Exception as exc:
            self._log(f"could not list releases: {exc}")
        self._populate_devices()
        self._populate_versions()

    def _populate_devices(self):
        self.handset_combo.clear()
        devices = {}
        for slug, maker, model, _chip in DEVICE_CATALOG:
            devices[slug] = f"{maker} {model}"
        # Devices seen in local/external images but absent from the catalog.
        for a in self._assets:
            dev = a.get("device")
            if dev and dev not in devices and dev not in ("universal", "all"):
                devices[dev] = dev.replace("_", " ").replace("-", " ").title()
        # The universal H700 image can also be flashed unpinned, letting the
        # card's onboard switcher pick the board.
        devices[SELECT] = "Generic H700 (onboard switcher)"
        for slug, display in sorted(devices.items(), key=lambda kv: (kv[1], kv[0])):
            self.handset_combo.addItem(display, slug)
        if self.handset_combo.count():
            self.handset_combo.setCurrentIndex(0)

    def _matching_assets(self, slug):
        if not slug:
            return []
        h700 = slug in H700_SLUGS or slug == SELECT
        out = []
        for a in self._assets:
            if a.get("device") == slug:
                out.append(a)
            elif a["universal"] and a.get("chip") == "h700" and h700:
                # The single H700 image applies to every H700 board.
                out.append(a)
        out.sort(key=lambda a: (a.get("date") or a.get("release") or "", a["name"]),
                reverse=True)
        return out

    def _populate_versions(self):
        self.version_combo.clear()
        for a in self._matching_assets(self.handset_combo.currentData()):
            self.version_combo.addItem(version_label(a), a)
        self._update_summary()

    def _pin_model(self, asset):
        """The board picked at the top *is* the pin for the universal H700 image;
        device-specific builds already carry their own model, so nothing is
        pinned for those."""
        slug = self.handset_combo.currentData()
        if asset.get("universal") and asset.get("chip") == "h700" and slug in H700_SLUGS:
            return slug
        return SELECT

    def _update_summary(self):
        self._hide_hover_tip()
        asset = self.version_combo.currentData()
        if not asset:
            self._tip_text = ""
            self.summary_label.setText("Select a device and version")
            return
        arch = architecture(asset.get("chip"))
        size = human(asset["size"]) if asset.get("size") else "size unknown"
        release = (asset.get("codename") or asset.get("release") or "").strip()
        release = release.capitalize() or "local build"
        date = _format_date(asset.get("date") or asset.get("release") or "")
        self.summary_label.setText(
            f"Architecture: {arch}\n"
            f"File: {asset['name']}  ({size})\n"
            f"Release: {release}" + (f"  ·  {date}" if date else "")
        )
        self.summary_label.setStyleSheet(self._summary_style())

        # Where the image lives / will be written to is detail, so it is only
        # revealed on hover.
        pin = self._pin_model(asset)
        if asset.get("path"):
            self._tip_text = f"Already on disk:\n{asset['path']}"
        else:
            self._tip_text = (
                f"Not downloaded yet — it will be saved to:\n"
                f"{os.path.join(self.cache_dir, asset['name'])}\n"
                f"from {asset.get('url', 'the knulli releases')}"
            )
        if pin != SELECT:
            self._tip_text += f"\nPinned board model: {pin}"
        self._apply_minimum_size()

    def _scan_devices(self):
        found = self._scanner()
        if not self.show_all_check.isChecked():
            found = [d for d in found if d["size"] <= MAX_DEFAULT_SIZE]
        return found

    def refresh_devices(self):
        self.devices = self._scan_devices() if self._scan_enabled else self.devices
        self._rebuild_combo()

    def poll_devices(self):
        """Detect a card being swapped or removed while it is selected."""
        if not self._scan_enabled:
            return
        fresh = self._scan_devices()
        selected_path = self.device_combo.currentData()
        old = {d["path"]: d for d in self.devices}
        new = {d["path"]: d for d in fresh}

        swap = removed = False
        if selected_path:
            if selected_path not in new:
                # One empty/short Get-Disk pass (PowerShell hiccup, a reader that
                # momentarily reports size 0) is far more common than the card
                # physically vanishing, so require two consecutive misses before
                # declaring it gone - otherwise a flash is aborted for nothing.
                self._miss_counts[selected_path] = \
                    self._miss_counts.get(selected_path, 0) + 1
                if self._miss_counts[selected_path] < 2:
                    return  # keep the selection and the list as they are
                removed = True
            else:
                self._miss_counts[selected_path] = 0
                if self._signature(old.get(selected_path)) != self._signature(new[selected_path]):
                    swap = True

        if swap or removed:
            self.devices = fresh
            self._rebuild_combo()
            # Force the user to re-pick the target after a swap/removal.
            self.device_combo.setCurrentIndex(-1)
            self.flash_button.setEnabled(False)
            if swap:
                self._log(
                    f"⚠ {selected_path} changed ({human(old[selected_path]['size'])} -> "
                    f"{human(new[selected_path]['size'])}); reselect the target before flashing"
                )
            else:
                self._log(f"⚠ {selected_path} was removed; pick a new target")
            if self._flashing and self._worker:
                self._log("target changed mid-flash; aborting the write")
                self._worker.interrupt()
        elif set(new) != set(old):
            # A new card appeared; refresh the list but keep the current selection.
            self.devices = fresh
            self._rebuild_combo()

    def update_device_info(self):
        idx = self.device_combo.currentIndex()
        if idx < 0:
            self.device_info.setText("no target selected")
            self.unmount_button.setEnabled(False)
            if not self._flashing:
                self.flash_button.setEnabled(False)
            return
        d = self.devices[idx]
        self._selected_signature = self._signature(d)
        if not self._flashing:
            self.flash_button.setEnabled(True)
        extra = ""
        if d["size"] < MIN_CARD_BYTES:
            extra = "  ⚠ below 16 GB minimum"
        kind = d.get("kind") or d.get("bus") or ("removable" if d["removable"] else "fixed")
        self.device_info.setText(
            f"{d['path']}  {device_label(d)}  {human(d['size'])}  {kind}{extra}"
        )
        self._apply_minimum_size()
        # Only offer unmounting for the selected device — never others.
        mounts = mounted_devices_for(d["path"])
        self.unmount_button.setEnabled(bool(mounts))
        self.unmount_button.setText(
            "Unmount target partitions" if mounts else "Target not mounted"
        )

    def on_unmount(self):
        target = self.device_combo.currentData()
        if not target:
            return
        cmd = base_command("unmount", "--device", target)
        # diskutil/umount normally work unprivileged for user-owned volumes;
        # fall back to elevation only if the plain attempt fails. On Windows the
        # CLI raises its own UAC prompt (there is no pipable sudo), so the
        # retry would ask the user twice.
        lines = list(run_flash(cmd, elevate=False))
        if not is_windows() and any(line.startswith("EXIT 1") for line in lines):
            lines = list(run_flash(cmd, elevate=True))
        for line in lines:
            self._log(line.rstrip())
        self.refresh_devices()

    # ---------------------------------------------------------------- action
    def on_flash(self):
        asset = self.version_combo.currentData()
        target = self.device_combo.currentData()
        if not asset:
            self._log("no image selected")
            return
        if not target:
            self._log("no target device selected")
            return
        image = asset.get("path") or asset.get("url")
        # Paths are handed to a process that does not share this window's working
        # directory (the elevated child started by Start-Process), so they must be
        # absolute before the countdown starts.
        if image and not image.startswith(("http://", "https://")):
            image = os.path.abspath(image)
        # The board model comes from the device selected above; generic/universal
        # non-H700 builds are flashed without a pin.
        model = self._pin_model(asset)
        verify = self.verify_box.isChecked()
        countdown = CONFIRM_COUNTDOWN

        idx = self.device_combo.currentIndex()
        device = self.devices[idx]

        # Re-scan right before flashing: the card may have been swapped since
        # the countdown started.
        if self._scan_enabled and is_block_device(target):
            fresh = self._scanner()
            current = next((d for d in fresh if d["path"] == target), None)
            if current is None:
                self._log(f"⚠ {target} is no longer connected; flash aborted")
                self.refresh_devices()
                return
            if self._signature(current) != self._signature(device):
                self._log(
                    f"⚠ {target} changed since you selected it "
                    f"({human(device['size'])} -> {human(current['size'])}); flash aborted. "
                    "Rescan and pick the card again."
                )
                self.refresh_devices()
                return
            device = current

        dialog = ConfirmDialog(asset["name"], device, model, verify, countdown)
        if dialog.exec() != QDialog.Accepted or dialog.cancelled:
            self._log("flash cancelled")
            return

        # The dialog already enforced the countdown; the CLI should write
        # immediately so the wait is not doubled.
        import tempfile

        self._cancel_file = os.path.join(
            tempfile.gettempdir(),
            f"knulli-burner-cancel-{os.getpid()}-{int(time.time() * 1000)}.txt",
        )
        cmd = build_command(image, target, model, verify, 0, self._cancel_file)
        elevate = needs_elevation(target) and not is_root()
        password = None
        if elevate:
            import shutil

            if is_windows():
                # Windows has no pipable sudo: the CLI re-runs itself through
                # the UAC prompt, so no password is collected here.
                self._log("the write needs administrator rights; accept the "
                          "Windows elevation prompt when it appears")
            elif shutil.which("sudo"):
                pdialog = PasswordDialog(target)
                if pdialog.exec() != QDialog.Accepted:
                    # On macOS the osascript fallback still offers the native
                    # system password dialog; on Linux cancel outright.
                    if not is_linux():
                        self._log(
                            "no password entered; using the macOS admin prompt instead")
                    else:
                        self._log("flash cancelled (no privileges)")
                        return
                password = pdialog.password or None
                if not password and is_linux():
                    self._log("no password entered; trying cached sudo")
            self._log("requesting elevated privileges for the write")
        self.progress.setValue(0)
        self._set_progress_text("")
        self._done_bytes = 0
        self.status_label.setText(PHASE_LABELS["countdown"])
        self.flash_button.setEnabled(False)
        self.unmount_button.setEnabled(False)
        self.cancel_button.setEnabled(True)
        self.phase = "countdown"
        self._flashing = True
        self._flash_target = target
        self._worker = FlashWorker(cmd, elevate, password, self._cancel_file)
        self._worker.progress.connect(self._on_progress)
        self._worker.log_line.connect(self._log)
        self._worker.phase.connect(self._on_phase)
        self._worker.finished.connect(self._on_finished)
        self._worker.start()

    def _on_phase(self, phase):
        self.phase = phase
        self.status_label.setText(PHASE_LABELS.get(phase, phase.capitalize()))
        if phase == "verifying":
            self.cancel_button.setText("Skip verification")
        elif phase == "flashing":
            self.cancel_button.setText("Abort flash")
        elif phase == "countdown":
            self.cancel_button.setText("Cancel")

    def _on_progress(self, done, total):
        self._done_bytes = done * 1024
        if total:
            self.progress.setRange(0, total)
            self.progress.setValue(done)
            pct = 100 * done // total
            self._set_progress_text(
                f"{pct}% — {human(done * 1024)} of {human(total * 1024)}"
            )
        else:
            self.progress.setValue(done)

    def on_cancel(self, confirm=True):
        if not self._worker or not self._worker.isRunning():
            return
        if self.phase in ("verifying", "written"):
            title, message, label = (
                "Skip verification?",
                "The image is fully written. Skipping the read-back check leaves "
                "the card unverified; the board-model pin is still applied.",
                "Skip verification",
            )
        elif self.phase in ("downloading", "decompressing", "countdown"):
            title, message, label = (
                "Abort before writing?",
                "Nothing has been written to the target yet.",
                "Abort",
            )
        elif self.phase == "pinning":
            title, message, label = (
                "Abort board-model pinning?",
                "The image is written, but the board model would not be pinned. "
                "You can pin it later with the patch command.",
                "Abort pinning",
            )
        else:
            written = human(self._done_bytes) if self._done_bytes else "nothing"
            title, message, label = (
                "Abort flash?",
                f"Aborting mid-flash leaves the target partially written "
                f"({written}). Re-flash the same image to recover.",
                "Abort flash",
            )
        if confirm:
            dialog = ConfirmActionDialog(title, message, label)
            if dialog.exec() != QDialog.Accepted:
                self._log("cancel declined — the operation continues")
                return
        if self.phase in ("verifying", "written"):
            self._log(
                "skipping read-back verification (the flash is already complete; "
                "the model pin will still be applied)"
            )
        else:
            written = human(self._done_bytes) if self._done_bytes else "nothing"
            self._log(
                f"aborting after {written} written — the target is partially "
                "written; re-flash the same image to recover"
            )
        self._worker.interrupt()
        self.cancel_button.setEnabled(False)

    def _on_finished(self, ok, message):
        self._flashing = False
        self._flash_target = None
        cancel_file = getattr(self, "_cancel_file", None)
        if cancel_file:
            try:
                os.remove(cancel_file)
            except OSError:
                pass
            self._cancel_file = None
        self.flash_button.setEnabled(True)
        self.cancel_button.setEnabled(False)
        self.cancel_button.setText("Cancel")
        self.unmount_button.setEnabled(True)
        if ok:
            self.progress.setValue(self.progress.maximum() or 1)
            self.status_label.setText("Done ✓")
            self._set_progress_text("100%")
            if self._worker and self._worker.cancelled:
                self._log("finished (cancelled early) — check the log above")
            else:
                self._log("flash completed successfully")
        else:
            self.status_label.setText(f"Failed — {message}")
            self._log(f"flash failed: {message}")
            # A failure is not "detail": open the panel so the reason is visible.
            self.open_details()


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(prog="knulli-burner gui")
    parser.add_argument("--local-dir", action="append", default=[])
    parser.add_argument("--no-banner", action="store_true",
                        help="start the window without the knulli banner image")
    parser.add_argument("--theme", choices=("dark", "light", "system"),
                        help="widget palette (default: dark on Linux, system "
                             "elsewhere; overrides KNULLI_BURNER_THEME)")
    parser.add_argument("--selftest", action="store_true",
                        help="construct the window and exit (no event loop)")
    parser.add_argument("--selftest-flash", metavar="WORKDIR",
                        help="run a small end-to-end flash+verify in WORKDIR")
    args = parser.parse_args(argv)

    from PySide6.QtWidgets import QApplication

    app = QApplication(["knulli-burner"])
    theme = apply_theme(app, args.theme)
    window = MainWindow(local_dirs=args.local_dir,
                        banner=False if args.no_banner else None)
    if args.selftest:
        print(f"GUI selftest OK ({window.handset_combo.count()} devices, "
              f"{window.version_combo.count()} versions, "
              f"{window.device_combo.count()} target cards, "
              f"{len(window._assets)} image assets, "
              f"banner={'yes' if window.banner else 'no'}, "
              f"theme={theme})")
        return 0
    if args.selftest_flash:
        import os
        import tempfile

        work = args.selftest_flash or tempfile.mkdtemp()
        os.makedirs(work, exist_ok=True)
        src = os.path.join(work, "selftest-src.img")
        dst = os.path.join(work, "selftest-dst.bin")
        data = os.urandom(16 * 1024 * 1024)
        with open(src, "wb") as fh:
            fh.write(data)
        worker = FlashWorker(build_command(src, dst, SELECT, True, 0), elevate=False)
        result = []
        worker.finished.connect(lambda ok, msg: result.append((ok, msg)))
        worker.run()
        ok, msg = result[0] if result else (False, "worker never reported")
        same = os.path.exists(dst) and open(dst, "rb").read() == data
        print(f"selftest flash: {'OK' if ok and same else 'FAILED'} ({msg})")
        return 0 if ok and same else 1
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
