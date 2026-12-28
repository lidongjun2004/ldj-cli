"""Allow running via `python -m xhs_cli`."""

from xhs_cli.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
