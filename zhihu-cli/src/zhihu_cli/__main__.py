"""Allow running via `python -m zhihu_cli`."""

from zhihu_cli.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
