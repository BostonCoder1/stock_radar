"""Provider selection and authorized scope validation."""

from enum import Enum
from typing import TypeVar
from stock_radar.ingestion.contracts.errors import PolicyError
from stock_radar.ingestion.contracts.provider_types import Provider, Scope

EnumValue = TypeVar("EnumValue", bound=Enum)


def allowed_scopes(provider: Provider | str) -> frozenset[Scope]:
    """Return the immutable scope set for an authorized provider."""
    provider = _coerce_enum(Provider, provider)
    return {
        Provider.MASSIVE: frozenset(
            (
                Scope.MARKET_PRICES,
                Scope.CORPORATE_ACTIONS,
                Scope.TICKER_REFERENCE,
            )
        ),
        Provider.FMP: frozenset((Scope.FUNDAMENTALS,)),
        Provider.SEC_EDGAR: frozenset(
            (
                Scope.FILINGS,
                Scope.FINANCIAL_FACTS,
                Scope.PRIMARY_FILING_DOCUMENT,
            )
        ),
    }[provider]


def _coerce_enum(enum_type: type[EnumValue], value: object) -> EnumValue:
    """Reject unsupported enum values without echoing caller input."""
    try:
        return enum_type(value)
    except (ValueError, TypeError):
        message = f"unsupported {enum_type.__name__.lower()}"
        raise PolicyError(message) from None
