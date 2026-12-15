"""Historical scope for the existing ticker-driven ingestion service."""

import sys
from stock_radar.ingestion.daily_ingestion import main as ingestion_main


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if "--historical" not in arguments:
        arguments.append("--historical")
    return ingestion_main(arguments)


if __name__ == "__main__":
    raise SystemExit(main())
