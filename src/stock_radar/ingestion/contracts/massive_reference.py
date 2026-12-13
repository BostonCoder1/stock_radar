"""Exact dated Massive ticker reference request identity."""

from dataclasses import dataclass
from datetime import date
import re

from stock_radar.ingestion.contracts.errors import PolicyError
from stock_radar.ingestion.contracts.financial_fact import is_issuer_cik
from stock_radar.ingestion.contracts.http_requests import PageRequest

TICKER_REFERENCE = "ticker_reference"
MASSIVE_REFERENCE_ORIGIN = "https://api.massive.com/v3/reference/tickers"
MAX_REFERENCE_REQUESTS = 24
GOOGL_ACCEPTANCE_ID = "googl-acceptance-2026-12-10"
_GOOGL_DATES = frozenset(
    (date(2025, 12, 1), date(2026, 11, 30), date(2026, 12, 10))
)
NVDA_ACCEPTANCE_ID = "nvda-isolated-acceptance-v1"
_NVDA_CONTEXT = ("XNAS", "USD", "CS", "0001045810")
_NVDA_BOUNDARIES = (date(2025, 12, 1), date(2026, 11, 30))
_GOOGL_CONTEXT = ("XNAS", "USD", "CS", "0001652044")
_COHORT = frozenset(
    (
        "AAPL",
        "AMZN",
        "CAT",
        "COST",
        "JPM",
        "MSFT",
        "NEE",
        "PG",
        "SPY",
        "UNH",
        "XOM",
    )
)


def parse_reference_date(value: object) -> date:
    if not isinstance(value, str):
        raise PolicyError("reference date must use YYYY-MM-DD")
    try:
        day = date.fromisoformat(value)
    except ValueError:
        raise PolicyError("invalid reference calendar date") from None
    if value != day.isoformat():
        raise PolicyError("reference date must use YYYY-MM-DD")
    return day


def _valid_code(value: str | None, pattern: str) -> bool:
    return value is None or (
        isinstance(value, str) and re.fullmatch(pattern, value) is not None
    )


@dataclass(frozen=True)
class DatedTickerReference:
    """One approved point observation, with optional expected source fields."""

    symbol: str
    requested_date: date
    authorization_id: str
    expected_mic: str | None = None
    expected_currency: str | None = None
    expected_security_type: str | None = None
    expected_cik: str | None = None

    def __post_init__(self) -> None:
        if type(self.requested_date) is not date:
            raise PolicyError(
                "ticker reference requires an exact calendar date"
            )
        if not isinstance(self.authorization_id, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", self.authorization_id
        ):
            raise PolicyError("invalid reference authorization identity")
        self._validate_symbol_scope()
        self._validate_context()

    def _validate_symbol_scope(self) -> None:
        if self.authorization_id in (GOOGL_ACCEPTANCE_ID, NVDA_ACCEPTANCE_ID):
            self._validate_acceptance_scope()
            return
        if type(self.symbol) is not str or self.symbol not in _COHORT:
            raise PolicyError(
                "ticker reference symbol outside approved cohort"
            )

    def _validate_acceptance_scope(self) -> None:
        if self.authorization_id == GOOGL_ACCEPTANCE_ID:
            if (
                self.symbol == "GOOGL"
                and self.requested_date in _GOOGL_DATES
                and self._expected_context() == _GOOGL_CONTEXT
            ):
                return
            raise PolicyError(
                "dated reference differs from GOOGL acceptance scope"
            )
        if (
            self.symbol != "NVDA"
            or not _nvda_reference_day(self.requested_date)
            or self._expected_context() != _NVDA_CONTEXT
        ):
            raise PolicyError(
                "dated reference differs from NVDA acceptance scope"
            )

    def _expected_context(self) -> tuple[str | None, ...]:
        return (
            self.expected_mic,
            self.expected_currency,
            self.expected_security_type,
            self.expected_cik,
        )

    def _validate_context(self) -> None:
        if not (
            _valid_code(self.expected_mic, r"[A-Z0-9]{4}")
            and _valid_code(self.expected_currency, r"[A-Z]{3}")
            and _valid_code(
                self.expected_security_type, r"[A-Z][A-Z0-9_]{0,15}"
            )
            and (self.expected_cik is None or is_issuer_cik(self.expected_cik))
        ):
            raise PolicyError("invalid expected ticker reference context")
        if self.symbol == "SPY" and self.expected_security_type not in (
            None,
            "ETF",
        ):
            raise PolicyError("SPY ticker reference requires ETF context")

    @property
    def request_id(self) -> str:
        return f"reference-{self.symbol}-{self.requested_date}"

    @property
    def page(self) -> PageRequest:
        return PageRequest(
            TICKER_REFERENCE,
            self.symbol,
            f"{MASSIVE_REFERENCE_ORIGIN}/{self.symbol}?date={self.requested_date}",
        )


def validate_reference_page(page: PageRequest) -> None:
    """Allow only the credential-free canonical dated reference page."""
    match = re.fullmatch(
        rf"{re.escape(MASSIVE_REFERENCE_ORIGIN)}/([A-Z]+)\?date=([0-9-]+)",
        page.url,
    )
    if match is None:
        raise PolicyError("invalid dated reference endpoint")
    symbol, day = match.groups()
    expected = _expected_reference_page(symbol, parse_reference_date(day))
    if expected != page:
        raise PolicyError("invalid dated reference page identity")


def _nvda_reference_day(day: date) -> bool:
    return day in _NVDA_BOUNDARIES or date(2026, 12, 1) <= day <= date(
        2026, 12, 31
    )


def _expected_reference_page(symbol: str, day: date) -> PageRequest:
    # Page framing has no authorization ID. The typed request authorizes scope.
    if symbol == "GOOGL":
        return DatedTickerReference(
            symbol, day, GOOGL_ACCEPTANCE_ID, *_GOOGL_CONTEXT
        ).page
    if symbol == "NVDA":
        return DatedTickerReference(
            symbol, day, NVDA_ACCEPTANCE_ID, *_NVDA_CONTEXT
        ).page
    return DatedTickerReference(symbol, day, "route").page
