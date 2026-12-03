"""Privilege elevation helper.

The GUI runs unprivileged; the actual block-device write is executed in a
child process elevated through the platform's standard prompt:

  Linux    sudo -S  (password piped in, works without a controlling terminal;
                     pkexec falls back where sudo is unavailable)
  macOS    sudo -S primary (GUI supplies the password), osascript
           "do shell script ... with administrator privileges" fallback which
           shows the native system dialog
  Windows  PowerShell Start-Process -Verb RunAs. The elevated process is a new
           process with no connection to our pipes, so its stdout is redirected
           to a temporary file that the parent tails — otherwise the GUI would
           never see a single PROGRESS line. `-Verb RunAs` and `-RedirectStandardOutput` are different
            parameter sets of Start-Process, so they cannot appear in one call:
            the elevated process is a second PowerShell that does the redirecting.

Plain-file targets (testing) never need elevation.
"""

from __future__ import annotations

import base64
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

from .platform import is_linux, is_macos, is_windows


def is_root():
    """Are we running with the privileges needed to write a raw disk?

    `os.geteuid()` is Unix-only: on Windows it does not exist, so the admin
    check goes through `IsUserAnAdmin`.
    """
    if is_linux() or is_macos():
        return os.geteuid() == 0
    if is_windows():
        try:
            import ctypes

            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False
    return False


def needs_elevation(target):
    """Only block devices need elevation; plain files do not."""
    return (target.startswith("/dev/") or target.startswith("\\\\.\\")
            or target.startswith("PhysicalDisk"))


def _ps_quote(value):
    """Quote a string for embedding in a PowerShell single-quoted literal."""
    return "'" + str(value).replace("'", "''") + "'"


def _child_script(cmd, output_file=None, error_file=None):
    r"""PowerShell that runs `cmd`, redirects its console to files, exits with its code.

    This is the part that actually launches the burner. `Start-Process` detaches
    the console of the process it starts, so without `-RedirectStandardOutput`
    / `-RedirectStandardError` the parent would see neither progress lines nor
    the "Access Denied" traceback.
    """
    launch = (
        f"Start-Process -FilePath {_ps_quote(cmd[0])} "
        f"-ArgumentList {_ps_quote(subprocess.list2cmdline(cmd[1:]))} -PassThru -Wait"
    )
    if output_file:
        launch += f" -RedirectStandardOutput {_ps_quote(output_file)}"
    if error_file:
        launch += f" -RedirectStandardError {_ps_quote(error_file)}"
    return (
        "$ErrorActionPreference = 'Stop'\n"
        f"try {{ $p = {launch} }}\n"
        "catch { Write-Error \"could not start the burner: $_\"; exit 1 }\n"
        "exit $p.ExitCode\n"
    )


def _posix_redirect(cmd, output_file=None, error_file=None):
    """`cmd` run through `sh` with stdout/stderr written to files.

    The Windows UAC child needs this because `Start-Process` detaches the child's
    console. The POSIX equivalent uses exactly the same redirect layout, so the
    tail in `iter_child_output` behaves the same on every platform (and the
    wrapper can be tested on Linux/macOS, where PowerShell is not installed).
    """
    script = " ".join(shlex.quote(c) for c in cmd)
    if output_file:
        script += f" > {shlex.quote(output_file)}"
    if error_file:
        script += f" 2> {shlex.quote(error_file)}"
    return ["sh", "-c", script]


def elevation_command(cmd, prefer_password=True, output_file=None, error_file=None,
                      elevate=True):
    """Wrap `cmd` so it runs elevated on the current platform.

    `sudo -S` is the primary path on Linux and macOS: it reads the password
    from stdin and therefore works without a controlling terminal. pkexec
    requires a controlling tty for its polkit agent; launched as a GUI
    subprocess it fails with 'no session for cookie' (exit 127), so sudo is
    the reliable path. On macOS with no password supplied, osascript's
    "with administrator privileges" shows the native system dialog instead.

    On Windows the UAC prompt is raised by `Start-Process -Verb RunAs`. Note the
    trap: `-Verb RunAs` and `-RedirectStandardOutput` belong to *different*
    parameter sets of Start-Process, so putting them in one call fails with
    "Parameter set cannot be resolved using the specified named parameters" and
    the flash silently never starts. The elevated process is therefore a second
    PowerShell, handed the child-launching script as `-EncodedCommand` (base64
    UTF-16, so no quoting can break on paths with spaces or apostrophes), and
    the outer wrapper propagates that child's exit code.

    `elevate=False` skips the elevation layer and runs the child-launching script
    directly: the same code path the GUI uses, minus the prompt, which is what
    the tests can exercise.

    When `output_file`/`error_file` are given on a POSIX system the command is
    wrapped in `sh -c "... > out 2> err"` so `iter_child_output` sees the same
    layout the UAC child produces.
    """
    if is_windows():
        inner = _child_script(cmd, output_file, error_file)
        if not elevate:
            return ["powershell", "-NoProfile", "-NonInteractive", "-Command", inner]
        encoded = base64.b64encode(inner.encode("utf-16-le")).decode("ascii")
        return ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                "$ErrorActionPreference = 'Stop'; "
                "try { $p = Start-Process -FilePath 'powershell.exe' -ArgumentList "
                f"'-NoProfile', '-NonInteractive', '-EncodedCommand', {_ps_quote(encoded)} "
                "-Verb RunAs -Wait -PassThru } "
                "catch { Write-Error \"elevation was declined or failed: $_\"; exit 1 } "
                "if (-not $p) { Write-Error 'elevation was declined or failed'; exit 1 } "
                "exit $p.ExitCode"]

    if output_file or error_file:
        cmd = _posix_redirect(cmd, output_file, error_file)
    if is_linux():
        if elevate:
            if shutil.which("sudo"):
                return ["sudo", "-S", "-p", "", *cmd]
            return ["pkexec", *cmd]
        return cmd
    if is_macos():
        if elevate and prefer_password and shutil.which("sudo"):
            return ["sudo", "-S", "-p", "", *cmd]
        if elevate:
            script = " ".join(shlex.quote(c) for c in cmd)
            return ["osascript", "-e",
                    f'do shell script "{script}" with administrator privileges']
        return cmd
    raise RuntimeError(f"unsupported platform: {sys.platform}")


def decode_encoded_command(script):
    """Return the PowerShell text carried by an `-EncodedCommand` argument."""
    start = script.index("-EncodedCommand") + len("-EncodedCommand")
    opening = script.index("'", script.index("'", start) + 1)
    return base64.b64decode(script[opening + 1:script.index("'", opening + 1)]).decode(
        "utf-16-le"
    )


def elevated_popen(cmd, env=None, elevate=True):
    """Start `cmd` elevated on Windows and return (proc, output_files).

    `Start-Process -Verb RunAs` shows the UAC prompt and detaches the child's
    console, so stdout and stderr are written to temporary files which the
    caller tails with `iter_child_output`. Without the stderr redirect, a
    failed write ("Access Denied", "could not open ...") would be invisible.

    The wrapper's own stderr is captured as well: if UAC is declined, or the
    elevated process cannot be created, that message is the only thing telling
    the user why nothing was written.
    """
    handle = tempfile.NamedTemporaryFile("w", delete=False, suffix=".burner.log")
    handle.close()
    errhandle = tempfile.NamedTemporaryFile("w", delete=False, suffix=".burner.err")
    errhandle.close()
    wrapper_err = tempfile.NamedTemporaryFile("w", delete=False,
                                             suffix=".burner.wrapper.err")
    wrapper_err.close()
    full_env = child_env()
    if env:
        full_env.update(env)
    proc = subprocess.Popen(
        elevation_command(cmd, output_file=handle.name, error_file=errhandle.name,
                          elevate=elevate),
        stdout=subprocess.DEVNULL,
        stderr=open(wrapper_err.name, "w"),
        env=full_env,
    )
    return proc, (handle.name, errhandle.name, wrapper_err.name)


def iter_child_output(proc, output_file=None):
    """Yield the child's output lines, tailing the redirect file(s) when needed.

    `output_file` may be a path or a sequence of paths (stdout then stderr).
    Only complete lines are yielded: a chunk that ends mid-line is held until
    the newline arrives, so the GUI never sees a truncated PROGRESS record.
    """
    if output_file is None:
        for line in proc.stdout:
            yield line
        return
    files = [output_file] if isinstance(output_file, str) else list(output_file)
    pending = [""] * len(files)
    offsets = [0] * len(files)
    while True:
        got = False
        for i, path in enumerate(files):
            try:
                with open(path, "rb") as fh:
                    fh.seek(offsets[i])
                    chunk = fh.read()
                    offsets[i] += len(chunk)
            except OSError:
                chunk = b""
            if chunk:
                got = True
                pending[i] += chunk.decode("utf-8", "replace")
                if "\n" in pending[i]:
                    lines = pending[i].split("\n")
                    pending[i] = lines.pop()
                    for line in lines:
                        yield line + "\n"
        if proc.poll() is not None:
            for i in range(len(files)):
                # The child is gone: whatever is left in the file is complete.
                try:
                    with open(files[i], "rb") as fh:
                        fh.seek(offsets[i])
                        pending[i] += fh.read().decode("utf-8", "replace")
                except OSError:
                    pass
                if pending[i]:
                    for line in pending[i].split("\n"):
                        if line:
                            yield line + "\n"
            for path in files:
                try:
                    os.remove(path)
                except OSError:
                    pass
            return
        if not got:
            time.sleep(0.25)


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
    controlling terminal is required. On Windows the UAC child's output is
    tailed from the redirect file.
    """
    if elevate and is_windows():
        proc, output_file = elevated_popen(cmd)
        yield from iter_child_output(proc, output_file)
        yield f"EXIT {proc.wait()}\n"
        return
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
