"""Window entry point (start.bat, PyInstaller). `app.py --smoke` runs the interface self-test."""
import sys

from photodup.ui.app import main

if __name__ == '__main__':
    sys.exit(main())
