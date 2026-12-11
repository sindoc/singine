"""Allow running singine as a module: python -m singine."""

from .command import main

if __name__ == '__main__':
    raise SystemExit(main())
