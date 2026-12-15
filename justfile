# Development tasks for knulli-image-burner.
#
# Mirrors the commands in .github/workflows/build.yml so local work and CI do
# the same thing. Everything runs through uv (the 2026 project manager):
# `uv sync` installs the project plus the dev group (pytest, ruff, ty,
# pyinstaller); `uv lock` writes uv.lock.
#
# Common flows:
#   just setup        first time: create .venv and install deps
#   just check        lint + typecheck + tests (CI gate)
#   just cli devices  drive the CLI, e.g. devices / models / images

set shell := ["bash", "-eu", "-o", "pipefail", "-c"]

# Virtualenv-relative interpreter and built binary, platform-aware.
venv_bin := if os_family() == "windows" { ".venv/Scripts" } else { ".venv/bin" }
py       := venv_bin + "/python"
bin      := if os_family() == "windows" { "dist/knulli-burner.exe" } else { "dist/knulli-burner" }

default: check

# Create .venv and install the project, the GUI extra and the dev group.
setup:
    uv sync --extra gui

# Launch the app (a bare invocation opens the GUI).
run:
    uv run python -m burner.cli

# Run the CLI with arbitrary arguments, e.g.: just cli devices, just cli models, just cli images
cli *args:
    uv run python -m burner.cli {{args}}

# Run the whole test suite (Qt offscreen, so it works headless).
test:
    QT_QPA_PLATFORM=offscreen uv run pytest tests/

[windows]
test:
    $env:QT_QPA_PLATFORM = "offscreen"; uv run pytest tests/

# Lint with ruff (safe core rule set).
lint:
    uv run ruff check src tests tools

# Type check with ty (baseline of pre-existing diagnostics in ty-baseline.json).
typecheck:
    uv run ty check

# CI-equivalent local gate: lint + typecheck + tests.
check: lint typecheck test

# Build the standalone binary with PyInstaller.
build:
    uv run pyinstaller -y knulli-burner.spec

# Smoke-test the built binary like CI does.
smoke:
    {{bin}} models
    {{bin}} devices
    QT_QPA_PLATFORM=offscreen {{bin}} gui --selftest

[windows]
smoke:
    $env:QT_QPA_PLATFORM = "offscreen"; {{bin}} models; {{bin}} devices; {{bin}} gui --selftest

# Remove build artifacts and caches.
clean:
    rm -rf build dist .pytest_cache

[windows]
clean:
    Remove-Item -Recurse -Force build, dist, .pytest_cache -ErrorAction SilentlyContinue