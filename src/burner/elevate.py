"""Privilege elevation helper.

The GUI runs unprivileged; the actual block-device write is executed in a
child process elevated through the platform's standard prompt:

  Linux    sudo -S  (password piped in, works without a controlling terminal;
                     pkexec falls back where sudo is unavailable)
  macOS    sudo -S primary (GUI supplies the password), osascript
           "do shell script ... with administrator privileges" fallback which
           shows the native system dialog
  Windows  PowerShell Start-Process -Verb RunAs

Plain-file targets (testing) never need elevation.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys


def is_root():
    if sys.platform.startswith("linux"):
        return os.geteuid() == 0
    return os.geteuid() == 0  # same on macOS


def needs_elevation(target):
    """Only block devices need elevation; plain files do not."""
    if sys.platform.startswith("linux") or sys.platform == "darwin":
        return target.startswith("/dev/")
    return target.startswith("\\\\.\\") or target.startswith("PhysicalDisk")


def elevation_command(cmd, prefer_password=True):
    """Wrap `cmd` so it runs elevated on the current platform.

    `sudo -S` is the primary path on Linux and macOS: it reads the password
    from stdin and therefore works without a controlling terminal. pkexec
    requires a controlling tty for its polkit agent; launched as a GUI
    subprocess it fails with 'no session for cookie' (exit 127), so sudo is
    the reliable path. On macOS with no password supplied, osascript's
    "with administrator privileges" shows the native system dialog instead.
    """
    if sys.platform.startswith("linux"):
        if shutil.which("sudo"):
            return ["sudo", "-S", "-p", "", *cmd]
        return ["pkexec", *cmd]
    if sys.platform == "darwin":
        if prefer_password and shutil.which("sudo"):
            return ["sudo", "-S", "-p", "", *cmd]
        script = " ".join(shlex.quote(c) for c in cmd)
        return ["osascript", "-e",
                f'do shell script "{script}" with administrator privileges']
    if os.name == "nt":
        prog, args = cmd[0], cmd[1:]
        arglist = ", ".join(f"'{a}'" for a in args)
        return ["powershell", "-NoProfile", "-Command",
                f"Start-Process -FilePath '{prog}' -ArgumentList {arglist} -Verb RunAs -Wait"]
    raise RuntimeError(f"unsupported platform: {sys.platform}")


def child_env():
    """Environment for the flash subprocess, ensuring the package is importable."""
    env = os.environ.copy()
    src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = src if not existing else src + os.pathsep + existing
    return env


def run_flash(cmd, elevate=False, password=None, prefer_password=True):
    """Run a flash command (optionally elevated), streaming stdout lines.

    When elevated with `sudo -S`, the password is piped on stdin so no
    controlling terminal is required.
    """
    if elevate:
        cmd = elevation_command(cmd, prefer_password=prefer_password or bool(password))
    stdin = subprocess.PIPE if password else None
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, env=child_env(), stdin=stdin)
    if password:
        try:
            proc.stdin.write(password + "\n")
            proc.stdin.close()
        except OSError:
            pass
    for line in proc.stdout:
        yield line
    code = proc.wait()
    yield f"EXIT {code}\n"
