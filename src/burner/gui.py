"""PySide6 GUI shell for the knulli image burner (M2).

Flow: pick image (local cache / knulli releases) -> pick target card (with
properties) -> choose model -> countdown + confirm -> flash with progress ->
verify (optional) -> patch boot partition. Device writes are executed in an
elevated child process; the GUI itself never needs root.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time

from PySide6.QtCore import QRectF, QSize, QEvent, QPoint, QThread, Signal, QTimer, Qt
from PySide6.QtGui import (QColor, QIcon, QImage, QPainter, QPainterPath, QPalette,
                           QPen, QPixmap)
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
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

from . import __version__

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
from .models import (CHIP_FAMILIES, CHIP_LABELS, DEVICE_CATALOG,
                     DEVICE_IMAGE_ALIASES, H700_DEVICES, SELECT, asset_covers,
                     architecture, catalog_chip)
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
    "flushing": "Writing to card…",
    "written": "Write complete — verifying…",
    "verifying": "Verifying read-back…",
    "pinning": "Pinning board model…",
    "done": "Done",
}

# Seconds of deliberate hover before the download-location tooltip appears.
HOVER_DELAY_MS = 1500

# Smallest the window can be dragged to: the controls need this much room.
# 624 px is exactly the fixed grid (210+260+86 + spacing) plus margins. The
# height floor is computed from the layout itself (see _apply_minimum_size);
# this constant is only an absolute safety net and must stay *below* any real
# content height, or its slack would reappear as dead space under Details.
MIN_WINDOW_WIDTH = 624
MIN_WINDOW_HEIGHT = 320

# The bug mark in the header sits on its own dark circular badge. The badge is
# always dark — it is the logo's own background — so it reads the same in light
# and dark themes. The logo is scaled to *fit* the circle (KeepAspectRatio), so
# the wings are never clipped.
LOGO_FILE = "knulli-logo.png"
APP_ICON_FILE = "knulli-icon.png"
BADGE_BG = "#14161A"
BADGE_BORDER = "#2E333A"
BADGE_SIZE = 34          # px diameter of the dark circle
BADGE_LOGO = 26          # px the bug mark is scaled to inside it
# Just tall enough for the badge (34 px) plus its rim; the title text fits
# inside the badge height, so the header adds no extra vertical space.
HEADER_HEIGHT = BADGE_SIZE + 2
# Height the log panel takes when the Details section is open; collapsed it
# contributes nothing to the layout, so the window hugs its content.
LOG_PANEL_HEIGHT = 140

# The board/image and target-card rows share a fixed grid so Rescan/Unmount end
# exactly under Refresh's right edge:
#   210 + 10 + 260 + 10 + 86  ==  374 + 10 + 86 + 10 + 96
BOARD_COMBO_WIDTH = 210
IMAGE_COMBO_WIDTH = 260
GHOST_BUTTON_WIDTH = 86
UNMOUNT_BUTTON_WIDTH = 96
ROW_SPACING = 10
TARGET_COMBO_WIDTH = BOARD_COMBO_WIDTH + IMAGE_COMBO_WIDTH - UNMOUNT_BUTTON_WIDTH
# Combos and buttons share one height so every row sits on a single line.
FIELD_HEIGHT = 38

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


SETTINGS_FILE = "settings.json"


def _read_settings(cache_dir):
    """GUI settings that survive restarts (currently: local image folders)."""
    try:
        with open(os.path.join(cache_dir, SETTINGS_FILE)) as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_settings(cache_dir, data):
    os.makedirs(cache_dir, exist_ok=True)
    path = os.path.join(cache_dir, SETTINGS_FILE)
    tmp = f"{path}.tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)   # atomic: a crash mid-write keeps the old settings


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
                elif kind == "U":
                    # decompression of a cached .gz before the write starts
                    self.phase.emit("decompressing")
                else:
                    self.phase.emit("flashing")
                self.progress.emit(int(parts[2]) >> 10, int(parts[3]) >> 10)
            elif line:
                if line.startswith("  starting in"):
                    self.phase.emit("countdown")
                elif line == "PHASE FLUSHING":
                    # the write is done; the card is absorbing the flush/fsync
                    self.phase.emit("flushing")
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


class DeviceScanWorker(QThread):
    """Device enumeration + mount lookup off the GUI thread.

    The 3 s target-list poll used to run list_devices() inline in a QTimer
    slot, i.e. on the event loop: a powershell.exe + WMI round-trip on
    Windows, or one diskutil call per disk on macOS, froze every click and
    repaint until the scan returned — the reported "lag since you select
    controls". The scan now runs here and the result is applied on the GUI
    thread via a queued signal.

    The mount state of every enumerated device is folded into the same pass
    (the Windows scanner answers disks and partitions in one query), so
    selecting a target card never has to spawn a query of its own either.
    """

    # devices is None when the enumeration crashed: no evidence either way,
    # so the caller must not read that as "all cards removed".
    scanned = Signal(object, object)

    def __init__(self, scanner, mounts_for, parent=None):
        super().__init__(parent)
        self._scanner = scanner
        self._mounts_for = mounts_for

    def run(self):
        try:
            devices = self._scanner()
        except Exception:
            devices = None
        mounts = {}
        for d in devices or []:
            if "mounts" in d:  # already folded into the Windows disk query
                found = d["mounts"]
            else:
                try:
                    found = self._mounts_for(d["path"])
                except Exception:
                    found = []
            mounts[d["path"]] = found
        self.scanned.emit(devices, mounts)


def _badge_pixmap(logo_pix):
    """Paint the circular badge and the bug mark onto one canvas. Drawing it
    ourselves guarantees the mark is dead-center — a QLabel's stylesheet border
    does not reliably centre its pixmap."""
    canvas = QImage(BADGE_SIZE, BADGE_SIZE, QImage.Format_ARGB32)
    canvas = QImage(BADGE_SIZE, BADGE_SIZE, QImage.Format_ARGB32)
    canvas.fill(Qt.transparent)
    painter = QPainter(canvas)
    painter.setRenderHint(QPainter.RenderHints.Antialiasing)
    # The circle itself is the badge: fill it dark, stroke its rim, and keep
    # the corners transparent so the badge reads as a disc, not a square.
    # The rim is inset by 1 px: a pen straddles its path, so drawing it at
    # the canvas edge would clip the top of the circle.
    painter.setPen(QPen(QColor(BADGE_BORDER), 1))
    painter.setBrush(QColor(BADGE_BG))
    painter.drawEllipse(1, 1, BADGE_SIZE - 2, BADGE_SIZE - 2)
    mark = logo_pix.scaled(BADGE_LOGO, BADGE_LOGO,
                           Qt.AspectRatioMode.KeepAspectRatio,
                           Qt.TransformationMode.SmoothTransformation).toImage()
    painter.drawImage((BADGE_SIZE - mark.width()) // 2,
                      (BADGE_SIZE - mark.height()) // 2, mark)
    painter.end()
    return QPixmap.fromImage(canvas)


WEB_SITE_URL = "https://knulli.org"


def _globe_icon(color):
    """Globe silhouette (outline + meridian + equator) in the theme's text
    colour, for the header's website button."""
    pm = QPixmap(32, 32)
    pm.fill(Qt.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHints.Antialiasing)
    pen = QPen(QColor(color))
    pen.setWidthF(2.0)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawEllipse(5, 5, 22, 22)     # outline
    painter.drawEllipse(11, 5, 10, 22)    # meridian
    painter.drawLine(5, 16, 27, 16)       # equator
    painter.end()
    return QIcon(pm)


def _folder_icon(color):
    """Solid folder silhouette in the theme's text colour, for the header
    picker button. Drawn instead of using an emoji so it matches both themes."""
    pm = QPixmap(32, 32)
    pm.fill(Qt.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHints.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(color))
    tab = QPainterPath()
    tab.moveTo(4, 7)
    tab.lineTo(13, 7)
    tab.lineTo(16, 11)
    tab.lineTo(4, 11)
    tab.closeSubpath()
    painter.drawPath(tab)
    body = QPainterPath()
    body.addRoundedRect(QRectF(4, 10, 24, 15), 2.5, 2.5)
    painter.drawPath(body)
    painter.end()
    return QIcon(pm)


class MainWindow(QMainWindow):
    def __init__(self, cache_dir=DEFAULT_CACHE_DIR, local_dirs=(), devices=None,
                 auto_poll=True, device_scanner=None, logo=None):
        super().__init__()
        self.setWindowTitle("knulli image burner")
        icon_path = resource_path(APP_ICON_FILE)
        if os.path.exists(icon_path):
            self.setWindowIcon(QIcon(icon_path))   # taskbar/Dock/window icon
        self.cache_dir = cache_dir
        # Folders picked in an earlier session survive restarts; dirs passed on
        # the command line are added for this run only.
        saved = _read_settings(cache_dir).get("local_dirs", [])
        if not isinstance(saved, list):
            saved = []
        self.local_dirs = [d for d in dict.fromkeys([*local_dirs, *saved])
                           if isinstance(d, str)]
        # Production enumeration lists every candidate drive and folds the
        # mount lookup into the same Windows query; the 256 GB size filter is
        # applied on the GUI thread from the "All drives" checkbox (the
        # scanner itself stays a plain callable so tests can inject one).
        self._scanner = device_scanner or (
            lambda: list_devices(show_all=True, with_mounts=True))
        self.show_all_check = QCheckBox("All drives")
        # Filled by refresh_devices() below when not given — scanning here
        # as well would enumerate twice before the window ever appears.
        self.devices = devices if devices is not None else []
        self._scan_enabled = device_scanner is not None or devices is None
        self._flashing = False
        self._flash_target = None
        self._selected_signature = None
        self._worker = None
        self._done_bytes = 0
        # Consecutive polls in which a selected device has been missing; a single
        # miss is usually a transient enumeration failure, not a removed card.
        self._miss_counts = {}
        # Background device scans (DeviceScanWorker): at most one in flight,
        # results applied on the GUI thread. _device_mounts caches the mount
        # state of every enumerated device so selecting a target never spawns
        # a mounted-volume query (a second PowerShell start on Windows).
        self._scan_worker = None
        self._scan_pending = None
        self._device_mounts = {}

        pal = self.palette()
        # Every flat style below is derived from the *applied* palette, so the
        # same widgets look right on dark, light and system themes.
        self._ui = {
            "border": adaptive_gray(pal, 0.45).name(),
            "muted": adaptive_gray(pal, 0.55).name(),
            "accent": pal.color(QPalette.Highlight).name(),
            "track": adaptive_gray(pal, 0.30).name(),
        }

        layout = QVBoxLayout()
        layout.setContentsMargins(24, 8, 24, 8)
        layout.setSpacing(12)
        central = QWidget()
        central.setLayout(layout)
        self.setCentralWidget(central)

        layout.addWidget(self._header(logo))

        # ── Board & image: one header, board + release + Refresh on one row ──
        # Each section keeps its label tight against its controls (5 px), while
        # the top-level layout spaces whole sections apart. Combos expand and
        # the buttons stay fixed, so every row ends flush with the window's
        # right margin: Refresh, Rescan, Unmount and Cancel share one edge.
        board_sec = QVBoxLayout()
        board_sec.setContentsMargins(0, 0, 0, 0)
        board_sec.setSpacing(5)
        board_sec.addWidget(self._section_label("Board & image"))
        self.handset_combo = QComboBox()
        self.handset_combo.setMinimumWidth(BOARD_COMBO_WIDTH)
        self.handset_combo.setFixedHeight(FIELD_HEIGHT)
        self.handset_combo.setStyleSheet(self._field_style())
        self.version_combo = QComboBox()
        self.version_combo.setMinimumWidth(IMAGE_COMBO_WIDTH)
        self.version_combo.setFixedHeight(FIELD_HEIGHT)
        self.version_combo.setStyleSheet(self._field_style())
        self.refresh_images_button = self._ghost_button("Refresh", GHOST_BUTTON_WIDTH)
        img_row = QHBoxLayout()
        img_row.setSpacing(ROW_SPACING)
        img_row.addWidget(self.handset_combo)
        img_row.addWidget(self.version_combo)
        img_row.addWidget(self.refresh_images_button)
        board_sec.addLayout(img_row)

        # Summary of the selection: SoC, the exact file that will be written and
        # the release it came from — three short lines, never one long one.
        # The download destination is deliberately not printed here; it shows up
        # as a floating tooltip after a deliberate hover.
        self.summary_label = QLabel("Select a device and version")
        self.summary_label.setWordWrap(True)
        self.summary_label.setStyleSheet(self._summary_style())
        board_sec.addWidget(self.summary_label)
        layout.addLayout(board_sec)

        # Hover tooltip as an overlay child of the central widget: a separate
        # top-level Tool window is positioned by the compositor on Wayland, so
        # it can land outside the app; a child always stays inside the window.
        self._tip_text = ""
        self._hover_tip = QLabel(self.centralWidget())
        self._hover_tip.setWordWrap(True)
        self._hover_tip.setMaximumWidth(420)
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

        # ── Target card: combo long enough that Rescan/Unmount end under Refresh ──
        target_sec = QVBoxLayout()
        target_sec.setContentsMargins(0, 0, 0, 0)
        target_sec.setSpacing(5)
        target_sec.addWidget(self._section_label("Target card"))
        self.device_combo = QComboBox()
        # The minimum keeps Rescan/Unmount lined up with Refresh even at the
        # smallest window; when the window is wider the combo absorbs the slack.
        self.device_combo.setMinimumWidth(TARGET_COMBO_WIDTH)
        self.device_combo.setFixedHeight(FIELD_HEIGHT)
        self.device_combo.setStyleSheet(self._field_style())
        self.refresh_devices_button = self._ghost_button("Rescan", GHOST_BUTTON_WIDTH)
        self.unmount_button = self._ghost_button("Unmount", UNMOUNT_BUTTON_WIDTH)
        self.unmount_button.setEnabled(False)
        dev_row = QHBoxLayout()
        dev_row.setSpacing(ROW_SPACING)
        dev_row.addWidget(self.device_combo)
        dev_row.addWidget(self.refresh_devices_button)
        dev_row.addWidget(self.unmount_button)
        target_sec.addLayout(dev_row)
        self.device_info = QLabel("no target selected")
        self.device_info.setStyleSheet(f"font-size: 10px; color: {self._ui['muted']};")
        target_sec.addWidget(self.device_info)
        layout.addLayout(target_sec)

        # ── Options + actions on one row: toggles left, Flash/Cancel flush right.
        # No inline safety line: the confirmation popup Flash opens already
        # states what will happen. ──
        self.show_all_check.setToolTip("Show external drives larger than 256 GB")
        self.show_all_check.setStyleSheet(self._checkbox_style(self._ui["muted"]))
        self.verify_box = QCheckBox("Verify written data")
        self.verify_box.setChecked(True)
        self.verify_box.setStyleSheet(
            self._checkbox_style(pal.color(QPalette.WindowText).name()))
        accent = pal.color(QPalette.Highlight)
        flash_fg = "#171A0F" if accent.lightness() > 50 else "#FFFFFF"
        self.flash_button = QPushButton("Flash")
        self.flash_button.setFixedSize(150, FIELD_HEIGHT)
        self.flash_button.setStyleSheet(f"""QPushButton {{
            background: {accent.name()}; color: {flash_fg}; border: none;
            border-radius: 10px; font-size: 13.5px; font-weight: 700;
        }}
        QPushButton:disabled {{ background: {self._ui['track']}; color: {self._ui['muted']}; }}""")
        # No fixed width: the label changes to "Abort flash" / "Skip
        # verification" mid-operation and must never clip.
        self.cancel_button = self._ghost_button("Cancel")
        self.cancel_button.setEnabled(False)
        opts_row = QHBoxLayout()
        opts_row.setSpacing(12)
        opts_row.addWidget(self.show_all_check)
        opts_row.addWidget(self.verify_box)
        opts_row.addStretch(1)
        opts_row.addWidget(self.flash_button)
        opts_row.addWidget(self.cancel_button)
        layout.addLayout(opts_row)

        # Stage label left, percentage right, thin accent bar below: macOS Qt
        # styles render progress bars thin and textless, so the numbers live in
        # labels.
        self.status_label = QLabel("Ready")
        self.status_label.setStyleSheet("font-size: 12.5px; font-weight: bold;")
        self.progress_label = QLabel("")
        self.progress_label.setStyleSheet(f"font-size: 11px; color: {self._ui['muted']};")
        # Only occupies a row when there is something to say; an empty label here
        # is what made the gap above the Details row look oversized.
        self.progress_label.setVisible(False)
        status_row = QHBoxLayout()
        status_row.addWidget(self.status_label)
        status_row.addStretch(1)
        status_row.addWidget(self.progress_label)
        layout.addLayout(status_row)
        self.progress = QProgressBar()
        self.progress.setValue(0)
        self.progress.setFixedHeight(6)
        self.progress.setTextVisible(False)
        self.progress.setStyleSheet(f"""QProgressBar {{
            background: {self._ui['track']}; border: none; border-radius: 3px;
        }}
        QProgressBar::chunk {{ background: {self._ui['accent']}; border-radius: 3px; }}""")
        layout.addWidget(self.progress)
        # The log is detail, not headline: closed by default so the window stays
        # compact, with the newest line echoed in the toggle row so nothing is
        # lost while it is shut.
        self.details_toggle = QPushButton("Details ▸")
        self.details_toggle.setFlat(True)
        self.details_toggle.setStyleSheet(
            f"padding: 4px 0; border: none; background: transparent; font-size: 12px;")
        self.details_hint = QLabel("")
        self.details_hint.setStyleSheet(self._hint_style())
        details_row = QHBoxLayout()
        details_row.setContentsMargins(0, 0, 0, 0)
        details_row.setSpacing(8)
        details_row.addWidget(self.details_toggle)
        details_row.addWidget(self.details_hint, 1)
        # Toggle and log live in one tight sub-layout: the collapsed log is
        # zero height, and its spacing is 6 px, so nothing dangles below the
        # Details line when the panel is shut.
        details_sec = QVBoxLayout()
        details_sec.setContentsMargins(0, 0, 0, 0)
        details_sec.setSpacing(6)
        details_sec.addLayout(details_row)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        # Collapsed the panel contributes no height at all, and the spacing
        # below the Details line closes too, so the window ends right there.
        self.log.setFixedHeight(0)
        self.log.setVisible(False)
        details_sec.addWidget(self.log)
        layout.addLayout(details_sec)
        self._details_sec = details_sec
        # The stretch keeps sections tight at the top instead of the layout
        # spreading every row apart when the window is taller than needed.
        layout.addStretch(1)
        self._details_open = False
        self._last_log_line = ""
        self.details_toggle.clicked.connect(self._toggle_details)

        self.refresh_images()
        self.refresh_devices()
        self._apply_minimum_size()

        self.refresh_images_button.clicked.connect(lambda: self.refresh_images(force=True))
        # Rescan and the "All drives" toggle go through the background scan:
        # the click must not freeze the window for the duration of the
        # enumeration (a PowerShell round-trip on Windows).
        self.refresh_devices_button.clicked.connect(lambda: self._request_scan("refresh"))
        self.show_all_check.stateChanged.connect(
            lambda _state: self._request_scan("refresh"))
        self.handset_combo.currentIndexChanged.connect(self._populate_versions)
        self.version_combo.currentIndexChanged.connect(self._update_summary)
        self.device_combo.currentIndexChanged.connect(self.update_device_info)
        self.unmount_button.clicked.connect(self.on_unmount)
        self.flash_button.clicked.connect(self.on_flash)
        self.cancel_button.clicked.connect(lambda: self.on_cancel())

        # Poll the device list so a card swap/removal is detected live. The
        # scan itself runs off the event loop (DeviceScanWorker): a synchronous
        # enumeration here would freeze every click for its duration.
        if auto_poll and self._scan_enabled:
            self.poll_timer = QTimer(self)
            self.poll_timer.setInterval(3000)
            self.poll_timer.timeout.connect(self._on_poll_tick)
            self.poll_timer.start()

    # ------------------------------------------------------ display helpers
    def _header(self, logo):
        """Compact title bar (badge height + rim): the bug mark on its own dark
        circular badge (always dark, in both themes), the wordmark, and the
        version chip."""
        pal = self.palette()
        bar = QFrame()
        bar.setFixedHeight(HEADER_HEIGHT)
        bar.setStyleSheet(
            f"background: {pal.color(QPalette.Window).name()}; "
            f"border-bottom: 1px solid {self._ui['border']};")
        h = QHBoxLayout(bar)
        # The bar already starts at the layout's 24 px margin; zeroing the
        # internal side margins keeps the badge flush with the section headers
        # and the version chip flush with the right edge. The 1 px top/bottom
        # padding sits the badge right below the window's top margin.
        h.setContentsMargins(0, 1, 0, 1)
        h.setSpacing(11)

        # Missing/typo'd logo file -> no badge, no error. logo=False disables it.
        self.logo = None
        logo_path = logo if isinstance(logo, str) else resource_path(LOGO_FILE)
        if logo is not False and logo_path:
            pix = QPixmap(logo_path)
            if not pix.isNull():
                badge = QLabel()
                badge.setFixedSize(BADGE_SIZE, BADGE_SIZE)
                badge.setStyleSheet("background: transparent; border: none;")
                badge.setPixmap(_badge_pixmap(pix))
                self.logo = badge
                h.addWidget(badge, alignment=Qt.AlignVCenter)

        title = QLabel("KNULLI IMAGE BURNER")
        title.setStyleSheet(
            f"color: {pal.color(QPalette.WindowText).name()}; font-size: 17px; "
            f"font-weight: 700; letter-spacing: 0.05em; background: transparent; border: none;")
        h.addWidget(title, alignment=Qt.AlignVCenter)
        h.addStretch(1)
        # Folder picker: chooses where local .img files live. The choice is
        # persisted (see _pick_local_dir), so it survives restarts. Sits left
        # of the version chip.
        self.folder_button = QPushButton()
        self.folder_button.setFixedSize(28, 28)
        self.folder_button.setIcon(_folder_icon(pal.color(QPalette.WindowText).name()))
        self.folder_button.setIconSize(QSize(16, 16))
        self.folder_button.setToolTip("Choose the folder with local knulli images")
        self.folder_button.setStyleSheet(
            "QPushButton { border: none; background: transparent; }"
            f"QPushButton:hover {{ background: {self._ui['track']}; border-radius: 6px; }}")
        self.folder_button.clicked.connect(self._pick_local_dir)
        h.addWidget(self.folder_button, alignment=Qt.AlignVCenter)

        # Website shortcut: opens knulli.org in the default browser.
        self.website_button = QPushButton()
        self.website_button.setFixedSize(28, 28)
        self.website_button.setIcon(_globe_icon(pal.color(QPalette.WindowText).name()))
        self.website_button.setIconSize(QSize(16, 16))
        self.website_button.setToolTip("Open knulli.org in your web browser")
        self.website_button.setStyleSheet(
            "QPushButton { border: none; background: transparent; }"
            f"QPushButton:hover {{ background: {self._ui['track']}; border-radius: 6px; }}")
        self.website_button.clicked.connect(self._open_website)
        h.addWidget(self.website_button, alignment=Qt.AlignVCenter)

        chip = QLabel(f"v{__version__}")
        chip.setStyleSheet(
            f"color: {self._ui['muted']}; font-size: 10.5px; padding: 2px 9px; "
            f"border: 1px solid {self._ui['border']}; border-radius: 10px; background: transparent;")
        h.addWidget(chip, alignment=Qt.AlignVCenter)
        return bar

    def _section_label(self, text):
        """One small all-caps header per section; the fields below it need no
        sub-labels of their own."""
        label = QLabel(text.upper())
        label.setStyleSheet(
            f"font-size: 10px; font-weight: 600; letter-spacing: 0.12em; "
            f"color: {self._ui['muted']}; background: transparent; border: none;")
        return label

    def _field_style(self):
        """Flat combo boxes: panel background, thin border, rounded corners."""
        pal = self.palette()
        return f"""QComboBox {{
            background: {pal.color(QPalette.Base).name()}; color: {pal.color(QPalette.WindowText).name()};
            border: 1px solid {self._ui['border']}; border-radius: 8px;
            padding: 5px 12px; font-size: 13px;
        }}
        QComboBox:hover {{ border-color: {self._ui['muted']}; }}
        QComboBox::drop-down {{ border: none; width: 26px; }}"""

    def _ghost_button(self, text, width=None):
        """Secondary buttons (Refresh, Rescan, Unmount, Cancel): outlined, not filled."""
        button = QPushButton(text)
        button.setFixedHeight(FIELD_HEIGHT)
        if width:
            button.setFixedWidth(width)
        button.setStyleSheet(f"""QPushButton {{
            background: transparent; color: {self.palette().color(QPalette.WindowText).name()};
            border: 1px solid {self._ui['border']}; border-radius: 8px;
            padding: 5px 14px; font-size: 12.5px;
        }}
        QPushButton:hover:!disabled {{ border-color: {self._ui['muted']}; }}
        QPushButton:disabled {{ color: {self._ui['muted']}; opacity: 0.45; }}""")
        return button

    def _checkbox_style(self, text_colour):
        """Small toggles with an explicit indicator: without it an unchecked
        QCheckBox draws no box at all under a stylesheet."""
        return f"""QCheckBox {{ font-size: 10px; color: {text_colour}; background: transparent; }}
QCheckBox::indicator {{ width: 13px; height: 13px; border: 1.5px solid {self._ui['border']};
    border-radius: 3px; background: {self.palette().color(QPalette.Base).name()}; }}
QCheckBox::indicator:checked {{ background: {self._ui['accent']}; border-color: {self._ui['accent']}; }}"""

    def _summary_style(self):
        """Theme-aware styling for the three-line image summary."""
        return f"font-size: 11px; color: {adaptive_gray(self.palette()).name()};"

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
        # Anchor it just below the summary block, clamped inside the window.
        central = self.centralWidget()
        pos = self.summary_label.mapTo(central, QPoint(0, self.summary_label.height() + 8))
        x = min(max(pos.x(), 4), max(4, central.width() - tip.width() - 4))
        y = min(max(pos.y(), 4), max(4, central.height() - tip.height() - 4))
        tip.move(x, y)
        tip.raise_()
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
        # Start exactly at that floor. Qt would otherwise open the window at
        # the layout's *preferred* size, and the trailing stretch would eat
        # the difference as dead space under the Details row.
        floor = self.minimumSize()
        self.resize(min(self.width(), floor.width()),
                    min(self.height(), floor.height()))

    def _apply_minimum_size(self):
        """Qt will shrink a window until widgets start clipping; the control
        stack's own height is the floor. Heights are exact because every field
        has a fixed size (FIELD_HEIGHT), so the layout's minimum is the real
        minimum — its sizeHint would add slack for the trailing stretch."""
        layout = self.centralWidget().layout()
        tight = layout.minimumSize()
        # tight.width() is already the fixed grid (210+260+86 + spacing) plus
        # the margins, so the window can never be narrower than the grid.
        self.setMinimumSize(max(MIN_WINDOW_WIDTH, tight.width()),
                            max(MIN_WINDOW_HEIGHT, tight.height() + 2))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Belt and braces: some compositors (notably labwc/Wayland) ignore the
        # minimum-size hint, so clamp the window back up from inside.
        floor = self.minimumSize()
        if self.width() < floor.width() or self.height() < floor.height():
            self.resize(max(self.width(), floor.width()),
                        max(self.height(), floor.height()))

    def _hint_style(self):
        return f"font-size: 12px; color: {adaptive_gray(self.palette()).name()};"

    def _toggle_details(self):
        self._details_open = not self._details_open
        was_open = self.log.height() > 0 or self._details_open
        self.log.setFixedHeight(LOG_PANEL_HEIGHT if self._details_open else 0)
        self.log.setVisible(self._details_open)
        # When collapsed the gap under the Details line closes completely.
        self._details_sec.setSpacing(6 if self._details_open else 0)
        self.details_toggle.setText("Details ▾" if self._details_open else "Details ▸")
        self.details_hint.setText("" if self._details_open else self._last_log_line)
        # The floor grows with the log so the window can never be squeezed below
        # what is actually on screen.
        self._apply_minimum_size()
        if self._details_open:
            # Expanding may push the window past its old size; Qt keeps a user-
            # enlarged window at that larger height, so grow to exactly fit.
            floor = self.minimumSize()
            self.resize(max(self.width(), floor.width()),
                        max(self.height(), floor.height()))
        elif was_open:
            # Collapsing only lowers the floor — shrink back down to it, or the
            # window keeps the enlarged height as dead space under Details.
            # Only when it was open: a window the user deliberately made taller
            # than the floor must not snap back on an unrelated toggle.
            floor = self.minimumSize()
            if self.height() > floor.height():
                self.resize(self.width(), floor.height())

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

    def closeEvent(self, event):
        # A scan still in flight must not outlive the window: a running
        # QThread destroyed at exit aborts the process. Bounded — a wedged
        # enumeration child must not be able to wedge the exit either.
        worker = self._scan_worker
        if worker is not None and worker.isRunning():
            worker.wait(3000)
        super().closeEvent(event)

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

    def _open_website(self):
        """Hand knulli.org to the default browser (never an in-app view)."""
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        QDesktopServices.openUrl(QUrl(WEB_SITE_URL))

    def _pick_local_dir(self):
        """Folder picker for local images; the choice is written to settings.json
        so the next session starts with the same folder."""
        from PySide6.QtWidgets import QFileDialog
        start = self.local_dirs[0] if self.local_dirs else os.path.expanduser("~")
        chosen = QFileDialog.getExistingDirectory(
            self, "Choose the folder with knulli images", start)
        if not chosen:
            return
        self.local_dirs = [chosen]
        _write_settings(self.cache_dir, {"local_dirs": [chosen]})
        self._log(f"local image folder: {chosen}")
        self.refresh_images()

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
        catalog_slugs = set()
        for slug, maker, model, _chip in DEVICE_CATALOG:
            catalog_slugs.add(slug)
            if maker == "Generic":
                # Unbranded boards are not offered as handsets; their images
                # still resolve through the catalog when a matching device or
                # board image is selected.
                continue
            devices[slug] = f"{maker} {model}"
        # Devices seen in local/external images but absent from the catalog.
        # Image tokens are not handsets: multi-device group builds (`trimui`,
        # `tsp`), board-image tokens (`rk3566`) and known misspellings all
        # resolve to real catalog devices through asset_covers(), so offering
        # them as device choices would list image names instead of hardware.
        group_tokens = {tok for _chip, tok in DEVICE_IMAGE_ALIASES}
        for a in self._assets:
            dev = (a.get("device") or "").replace("_", "-").lower()
            if not dev or dev in ("universal", "all"):
                continue
            if dev in catalog_slugs or dev in group_tokens:
                continue
            if dev in CHIP_LABELS or dev in CHIP_FAMILIES:
                continue  # board image token, e.g. knulli-rk3568-rk3566-devel
            devices[dev] = dev.replace("-", " ").title()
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
            # per-device tokens, multi-device aliases and universal board
            # images (same chip family) all resolve here
            if asset_covers(a, slug):
                out.append(a)
            elif a["universal"] and a.get("chip") == "h700" and h700:
                # The single H700 image applies to every H700 board.
                out.append(a)
        out.sort(key=lambda a: (a.get("date") or a.get("release") or "", a["name"]),
                reverse=True)
        return out

    def _populate_versions(self):
        self.version_combo.clear()
        slug = self.handset_combo.currentData()
        assets = self._matching_assets(slug)
        for a in assets:
            self.version_combo.addItem(version_label(a), a)
        if not assets and slug:
            # knulli knows this device but publishes no image for it (yet):
            # keep the selector honest instead of showing an empty list.
            self.version_combo.addItem("No image available", None)
        self._update_summary()

    def _pin_model(self, asset):
        """The board picked at the top *is* the pin for the universal H700 image;
        device-specific builds already carry their own model, so nothing is
        pinned for those."""
        slug = self.handset_combo.currentData()
        if asset.get("universal") and asset.get("chip") == "h700" and slug in H700_SLUGS:
            return slug
        return SELECT

    def _update_flash_button(self):
        """Flash needs both a target card and an actual image; devices knulli
        publishes no image for (the combo shows the placeholder) stay disabled.
        Mid-flash the worker owns the button state, so this is a no-op then."""
        if self._flashing:
            return
        ready = (self.version_combo.currentData() is not None
                 and self.device_combo.currentIndex() >= 0)
        self.flash_button.setEnabled(ready)

    def _update_summary(self):
        self._hide_hover_tip()
        asset = self.version_combo.currentData()
        if not asset:
            self._tip_text = ""
            slug = self.handset_combo.currentData()
            chip = catalog_chip(slug) if slug else None
            if chip:
                # A known device without a published image: still tell the
                # user what the hardware is, with nothing to flash.
                self.summary_label.setText(
                    f"Architecture: {architecture(chip)}\n"
                    "File: N/A\n"
                    "Release: N/A"
                )
            else:
                self.summary_label.setText("Select a device and version")
            self._update_flash_button()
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
        self._update_flash_button()

    def _scan_devices(self):
        found = self._scanner()
        if not self.show_all_check.isChecked():
            found = [d for d in found if d["size"] <= MAX_DEFAULT_SIZE]
        return found

    def refresh_devices(self):
        self.devices = self._scan_devices() if self._scan_enabled else self.devices
        self._rebuild_combo()

    def _on_poll_tick(self):
        """The 3 s timer fires here: kick a background scan, never enumerate
        on the event loop (see DeviceScanWorker)."""
        if not self._scan_enabled:
            return
        self._request_scan("poll")

    def _request_scan(self, mode):
        """Start a background device scan — at most one at a time.

        A dropped poll tick costs nothing (the next one comes in 3 s); an
        explicit refresh request arriving while a scan is in flight is
        remembered and re-run as soon as the current one lands, so a Rescan
        click is never silently dropped."""
        running = self._scan_worker
        if running is not None and running.isRunning():
            if mode == "refresh":
                self._scan_pending = "refresh"
            return
        self._scan_pending = None
        worker = DeviceScanWorker(self._scanner, mounted_devices_for)
        # Bind the mode at request time: a result delivered after a newer
        # request must not be applied with the newer request's semantics.
        worker.scanned.connect(
            lambda devices, mounts, mode=mode:
            self._on_devices_scanned(devices, mounts, mode))
        self._scan_worker = worker
        worker.start()

    def _on_devices_scanned(self, devices, mounts, mode):
        """Apply a background scan result. Runs on the GUI thread (queued
        connection); the size filter follows the checkbox as of now, not as
        of the scan."""
        pending, self._scan_pending = self._scan_pending, None
        if devices is None:
            return  # the enumeration crashed: not evidence of a removal
        if not self.show_all_check.isChecked():
            devices = [d for d in devices if d["size"] <= MAX_DEFAULT_SIZE]
        self._device_mounts = mounts
        if mode == "refresh":
            self.devices = devices
            self._rebuild_combo()
        else:
            self._apply_device_scan(devices)
        if pending:
            self._request_scan(pending)

    def poll_devices(self):
        """One synchronous scan + apply. The production timer goes through
        _request_scan/_on_devices_scanned so the enumeration (a
        powershell.exe round-trip on Windows, N diskutil calls on macOS)
        never runs on the event loop; this entry point remains for tests
        and explicit callers."""
        if not self._scan_enabled:
            return
        self._apply_device_scan(self._scan_devices())

    def _apply_device_scan(self, fresh):
        """Detect a card being swapped or removed while it is selected."""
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
            self._update_flash_button()
            return
        d = self.devices[idx]
        self._selected_signature = self._signature(d)
        self._update_flash_button()
        extra = ""
        if d["size"] < MIN_CARD_BYTES:
            extra = "  ⚠ below 16 GB minimum"
        kind = d.get("kind") or d.get("bus") or ("removable" if d["removable"] else "fixed")
        self.device_info.setText(
            f"{d['path']}  {device_label(d)}  {human(d['size'])}  {kind}{extra}"
        )
        self._apply_minimum_size()
        # Only offer unmounting for the selected device — never others. The
        # label stays short so it fits the fixed grid width; the tooltip carries
        # the detail. Mount state comes from the last background scan; only a
        # cold cache (the first scan still in flight) pays for a direct query.
        if d["path"] in self._device_mounts:
            mounts = self._device_mounts[d["path"]]
        else:
            mounts = mounted_devices_for(d["path"])
        self.unmount_button.setEnabled(bool(mounts))
        self.unmount_button.setToolTip(
            "Unmount the mounted partitions of this card only" if mounts
            else "No partitions are mounted on this card")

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
        elif phase in ("flashing", "flushing"):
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
        elif self.phase == "flushing":
            # The bytes are all handed to the OS; aborting now would race the
            # flush, so this is a wait, not an abort.
            title, message, label = (
                "The write is finishing?",
                "Every byte has been written — the card is absorbing the last "
                "of the cache. Aborting now cannot undo any of it; let it finish.",
                "OK",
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
        elif self.phase == "flushing":
            # Nothing to abort: every byte is already handed to the OS and the
            # card is draining its cache. Interrupting would only race the flush.
            self._log("the write is finishing — letting the flush complete")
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
        self.cancel_button.setEnabled(False)
        self.cancel_button.setText("Cancel")
        self.unmount_button.setEnabled(True)
        # Re-evaluate: the flash stays disabled while no image is selected or
        # the device offers none.
        self._update_flash_button()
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
    parser.add_argument("--no-logo", action="store_true",
                        help="start the window without the knulli logo badge")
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
                        logo=False if args.no_logo else None)
    if args.selftest:
        print(f"GUI selftest OK ({window.handset_combo.count()} devices, "
              f"{window.version_combo.count()} versions, "
              f"{window.device_combo.count()} target cards, "
              f"{len(window._assets)} image assets, "
              f"logo={'yes' if window.logo else 'no'}, "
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
