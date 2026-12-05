"""Compatibility entrypoint for the EventEdge CLI."""

from tradingagents.cli import main


if __name__ == "__main__":
    raise SystemExit(main())
