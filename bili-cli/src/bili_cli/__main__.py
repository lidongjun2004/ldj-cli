"""Allow running via `python -m bili_cli`."""

from bili_cli.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
