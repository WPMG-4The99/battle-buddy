"""Windowed Windows entry. Same as `python -m battlebuddy ui`. No account."""

import sys

from battlebuddy.ui.app import run_fire_splash, run_ui


def main() -> None:
    args = sys.argv[1:]
    if args and args[0] == "--fire":
        raise SystemExit(run_fire_splash(" ".join(args[1:]) or "reminder"))
    raise SystemExit(run_ui())


if __name__ == "__main__":
    main()
