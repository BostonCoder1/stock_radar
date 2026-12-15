"""Read-only storage integrity and research metadata coverage reporting."""

from contextlib import closing
from pathlib import Path
import sqlite3
from typing import Any


def database_report(database: Path) -> dict[str, Any]:
    """Inspect stored coverage without migrations, downloads or data writes.

    Stored PIT classifications are metadata counts, not cutoff eligibility or
    certification. Missing sessions require the separate calendar-aware planner.
    """
    with closing(
        sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    ) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        counts = {
            name: connection.execute(
                f"SELECT count(*) FROM {name}"
            ).fetchone()[0]
            for name in ("stock_prices", "sec_filings", "financial_facts")
            if name in tables
        }
        coverage = []
        if "stock_prices" in tables:
            coverage = [
                dict(row)
                for row in connection.execute(
                    "SELECT ticker,count(*) AS observations,min(session_date) AS first_date,max(session_date) AS last_date FROM stock_prices GROUP BY ticker ORDER BY ticker"
                )
            ]
        research = {}
        for table in ("stock_prices", "financial_facts"):
            if table not in tables:
                continue
            columns = {
                row[1]
                for row in connection.execute(f"PRAGMA table_info({table})")
            }
            if "research_pit_status" in columns:
                research[table] = {
                    str(row[0]): row[1]
                    for row in connection.execute(
                        f"SELECT research_pit_status,count(*) FROM {table} GROUP BY research_pit_status"
                    )
                }
        duplicates = (
            connection.execute(
                "SELECT count(*) FROM (SELECT ticker,session_date FROM stock_prices GROUP BY ticker,session_date HAVING count(*)>1)"
            ).fetchone()[0]
            if "stock_prices" in tables
            else 0
        )
        return {
            "mode": "READ_ONLY_METADATA_AUDIT",
            "counts": counts,
            "coverage": coverage,
            "research_pit_classifications": research,
            "ticker_date_groups_with_multiple_versions": duplicates,
            "integrity": [
                row[0] for row in connection.execute("PRAGMA integrity_check")
            ],
            "foreign_key_violations": [
                tuple(row)
                for row in connection.execute("PRAGMA foreign_key_check")
            ],
            "limitations": [
                "Metadata classification counts do not establish decision-cutoff eligibility.",
                "Multiple ticker/date rows may be legitimate revisions; counts do not alone indicate duplicates.",
                "Missing-session and admission checks remain in calendar-aware ingestion planning and validators.",
            ],
        }
