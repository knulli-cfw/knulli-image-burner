r"""Windows elevation plumbing.

The real UAC prompt cannot be exercised in a test, but everything around it
can: the PowerShell wrapper that raises it, the child-launching script it runs
elevated, the stdout redirect it needs (Start-Process detaches the console),
the exit-code propagation, and the tail that feeds progress lines back to the
GUI.
"""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from burner import elevate


CMD = [sys.executable, "-m", "burner.cli", "flash", "--image", "x.img",
       "--target", "\\\\.\\PhysicalDrive4"]


def pretend_windows(monkeypatch):
    """Drive the PowerShell wrapper on Linux/macOS.

    Only the platform check and the shell are swapped: the script the wrapper
    builds, the encoded-command handoff and the exit-code propagation are the
    same text the real UAC path uses, so the construction can be asserted
    everywhere. Tests that *execute* PowerShell still skip when it is absent.
    """
    monkeypatch.setattr(elevate, "is_windows", lambda: True)


def test_runas_and_redirect_are_separate_processes(monkeypatch):
    r"""`Start-Process -Verb RunAs -RedirectStandardOutput` is not a valid
    parameter set: PowerShell rejects it with "Parameter set cannot be resolved
    using the specified named parameters", the elevated child never starts, and
    the GUI reports success with nothing written. The wrapper therefore starts a
    second PowerShell elevated with -Verb RunAs, and that one does the
    redirecting."""
    pretend_windows(monkeypatch)
    wrapped = elevate.elevation_command(CMD, output_file="C:\\out.log",
                                        error_file="C:\\err.log")
    assert wrapped[:3] == ["powershell", "-NoProfile", "-NonInteractive"]
    outer = wrapped[-1]
    assert "-Verb RunAs" in outer
    assert "-RedirectStandardOutput" not in outer
    assert "exit $p.ExitCode" in outer

    inner = elevate.decode_encoded_command(outer)
    assert "-Verb RunAs" not in inner
    assert "-RedirectStandardOutput 'C:\\out.log'" in inner
    assert "-RedirectStandardError 'C:\\err.log'" in inner
    assert "exit $p.ExitCode" in inner


def test_single_quotes_in_paths_survive_powershell(monkeypatch):
    pretend_windows(monkeypatch)
    cmd = ["python.exe", "flash", "--image", "it's a test.img"]
    script = elevate.elevation_command(cmd, output_file="C:\\out.log")[-1]
    assert "it''s a test.img" in elevate.decode_encoded_command(script)


def _powershell_parse_errors(script_text):
    """Run the PowerShell AST parser over `script_text` without executing it.

    `powershell -Command` does not put trailing arguments into `$args`, so the
    script is handed through an environment variable. Returns the list of parse
    error messages (empty when the script is valid).
    """
    path = Path(tempfile.mkdtemp()) / "wrapper.ps1"
    path.write_text(script_text, encoding="utf-8")
    env = dict(os.environ, KNULLI_SCRIPT=str(path))
    result = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "$errors = @(); "
         "[System.Management.Automation.Language.Parser]::ParseFile("
         "$env:KNULLI_SCRIPT, [ref]$null, [ref]$errors); "
         "$errors | ForEach-Object { Write-Output $_.Message }; exit $errors.Count"],
        capture_output=True, text=True, env=env,
    )
    return result.stdout.splitlines() if result.returncode else []


def test_wrapper_is_parsable_powershell(monkeypatch):
    """The wrapper is executed by the real shell, so a syntax error in it is a
    silent no-op — parse it with the PowerShell AST parser before trusting it.
    (This is exactly how the `Where-Object { not ... }` bug hid itself.)"""
    if not shutil.which("powershell"):
        pytest.skip("powershell is not available")
    pretend_windows(monkeypatch)
    script = elevate.elevation_command(CMD, output_file="C:\\out.log",
                                       error_file="C:\\err.log")[-1]
    assert not _powershell_parse_errors(script)
    assert not _powershell_parse_errors(
        elevate._child_script(CMD, "C:\\out.log", "C:\\err.log")
    )


def test_child_output_and_exit_code_are_tailed():
    """The same child-launching script the elevated path uses, minus the UAC
    verb, run for real: progress on stdout, the failure on stderr, and the
    child's exit code propagated through the wrapper."""
    proc, output = elevate.elevated_popen(
        [sys.executable, "-c", "print('PROGRESS W 1024 2048'); print('Done.'); "
                               "import sys; print('Access Denied', file=sys.stderr); "
                               "sys.exit(3)"],
        elevate=False,
    )
    lines = [line.rstrip() for line in elevate.iter_child_output(proc, output)]
    assert "PROGRESS W 1024 2048" in lines
    assert "Done." in lines
    assert "Access Denied" in lines      # stderr is not silently dropped
    assert proc.wait() == 3
    for path in output:
        assert not os.path.exists(path)  # the tail cleans up after itself


def test_declined_uac_is_visible_as_an_error(monkeypatch):
    """If elevation fails, the wrapper's stderr must reach the log and the exit
    code must be non-zero, or the GUI says 'Done' with nothing written."""
    # The point is not PowerShell itself: whatever the wrapper runs, its stderr
    # must reach the log and its non-zero exit code must survive.
    if os.name == "nt":
        fake = ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                "Write-Error 'elevation declined'; exit 1"]
    else:
        fake = ["sh", "-c", "echo 'elevation declined' >&2; exit 1"]
    monkeypatch.setattr(elevate, "elevation_command", lambda cmd, **kw: fake)
    proc, output = elevate.elevated_popen(["knulli-burner.exe", "flash"])
    lines = [line.rstrip() for line in elevate.iter_child_output(proc, output)]
    assert any("elevation declined" in line for line in lines)
    assert proc.wait() == 1


def test_is_root_works_without_geteuid():
    """`os.geteuid` does not exist on Windows: is_root must not raise."""
    if not hasattr(os, "geteuid"):
        assert elevate.is_root() in (True, False)
