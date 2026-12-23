"""MCP server for scanning skelbiu.lt listings and evaluating bargains."""

__version__ = "0.1.0"


def main() -> None:
    from .server import main as _main

    _main()
