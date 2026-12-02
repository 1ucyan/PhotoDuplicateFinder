"""Command-line entry point (photodup-cli.exe). See `cli.py --help`."""
import sys

from photodup.cli import main

if __name__ == '__main__':
    sys.exit(main())
