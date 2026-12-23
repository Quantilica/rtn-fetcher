"""Standalone command-line interface for rtn-fetcher."""

from __future__ import annotations

from quantilica.core.standalone import load_host_app, standalone_main

app, _PLUGIN_ERROR = load_host_app(f"{__package__}.plugin")


def main(argv: list[str] | None = None) -> None:
    """Execute the command-line interface.

    Args:
        argv: Optional list of command-line arguments.

    Raises:
        SystemExit: Always, with code 0 on success (via Typer) or 1 if the host
            (typer/rich/quantilica-cli) is not installed.
    """
    standalone_main(app, _PLUGIN_ERROR, install_name="rtn", argv=argv)


if __name__ == "__main__":
    main()
