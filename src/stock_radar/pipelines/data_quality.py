"""Read-only database integrity and stored research coverage CLI."""

from argparse import ArgumentParser
import json
from pathlib import Path
import sqlite3
from stock_radar.ingestion.persistence.diagnostics import database_report


def main(argv: list[str] | None = None) -> int:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database", type=Path, default=Path("data/stock_radar.sqlite")
    )
    args = parser.parse_args(argv)
    try:
        report = database_report(args.database)
    except (OSError, sqlite3.Error) as error:
        print(json.dumps({"status": "unavailable", "reason": str(error)}))
        return 2
    print(json.dumps(report, sort_keys=True))
    return (
        0
        if report["integrity"] == ["ok"]
        and not report["foreign_key_violations"]
        else 1
    )


if __name__ == "__main__":
    raise SystemExit(main())
