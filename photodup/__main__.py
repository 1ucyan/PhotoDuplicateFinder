"""`python -m photodup` opens the window; with arguments it works as a command-line tool."""
import sys


def main():
    if len(sys.argv) > 1 and sys.argv[1] != '--smoke':
        from .cli import main as cli_main
        sys.exit(cli_main())
    from .ui.app import main as gui_main
    sys.exit(gui_main())


if __name__ == '__main__':
    main()
