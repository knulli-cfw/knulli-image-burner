"""Frozen-binary entry point: works for both the CLI and the GUI subcommand."""
import sys

from burner.cli import main

if __name__ == "__main__":
    sys.exit(main())
