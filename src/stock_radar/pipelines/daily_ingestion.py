"""Incremental ingestion CLI; plan and dry-run never make live requests."""

from stock_radar.ingestion.daily_ingestion import main

if __name__ == "__main__":
    raise SystemExit(main())
