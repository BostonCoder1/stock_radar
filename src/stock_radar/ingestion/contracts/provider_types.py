"""Authorized providers and ingestion scopes."""

from enum import Enum


class Provider(str, Enum):
    """Closed set of authorized ingestion sources."""

    MASSIVE = "massive"
    FMP = "fmp"
    SEC_EDGAR = "sec_edgar"


class Scope(str, Enum):
    """Data categories supported by the request policy."""

    MARKET_PRICES = "market_prices"
    TICKER_REFERENCE = "ticker_reference"
    CORPORATE_ACTIONS = "corporate_actions"
    FUNDAMENTALS = "fundamentals"
    PRIMARY_FILING_DOCUMENT = "primary_filing_document"
    FILINGS = "filings"
    FINANCIAL_FACTS = "financial_facts"
