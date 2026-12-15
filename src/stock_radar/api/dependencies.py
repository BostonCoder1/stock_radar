"""Read-only application configuration and database helpers."""

from contextlib import closing
from pathlib import Path
import os
import sqlite3


PROJECT_ROOT = Path(__file__).resolve().parents[3]
DATABASE = Path(
    os.environ.get(
        "STOCK_RADAR_DATABASE", PROJECT_ROOT / "data/stock_radar.sqlite"
    )
).expanduser()
EVIDENCE_DIR = PROJECT_ROOT / "docs/final_project/evidence"


def read_connection() -> sqlite3.Connection:
    """Open the configured SQLite database in read-only mode."""
    if not DATABASE.is_file():
        raise FileNotFoundError("Stock Radar SQLite database is unavailable")
    connection = sqlite3.connect(
        DATABASE.resolve().as_uri() + "?mode=ro", uri=True, timeout=3
    )
    connection.row_factory = sqlite3.Row
    return connection


def database_counts() -> dict[str, int]:
    """Read global table counts without opening a write-capable connection."""
    with closing(read_connection()) as connection:
        return {
            table: int(
                connection.execute(f"SELECT count(*) FROM {table}").fetchone()[
                    0
                ]
            )
            for table in (
                "raw_payloads",
                "stock_prices",
                "sec_filings",
                "financial_facts",
            )
        }
