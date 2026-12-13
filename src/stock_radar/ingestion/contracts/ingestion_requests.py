"""Immutable ingestion requests and validated acquisition inputs."""

from dataclasses import dataclass
from stock_radar.ingestion.contracts.filing_record import SecPrimaryDocument
from stock_radar.ingestion.contracts.massive_reference import (
    DatedTickerReference,
)
from datetime import date, datetime
from stock_radar.ingestion.contracts.errors import PolicyError
from stock_radar.ingestion.contracts.provider_types import Provider, Scope
from stock_radar.ingestion.contracts.provider_config import ProviderConfig
from stock_radar.ingestion.policy.provider_policy import (
    allowed_scopes,
    _coerce_enum,
)
from stock_radar.ingestion.policy.input_validation import (
    _validate_run_or_request_id,
    _canonicalize_identifiers,
    _canonicalize_ciks,
    _validate_identifiers,
    _validate_date_window,
    _normalize_cutoff_to_utc,
)


@dataclass(frozen=True)
class IngestionRequest:
    """Frozen canonical request; dates do not establish data availability."""

    run_id: str
    request_id: str
    provider: Provider
    scope: Scope
    start_date: date
    end_date: date
    cutoff: datetime
    symbols: tuple[str, ...] = ()
    ciks: tuple[str, ...] = ()
    primary_document: SecPrimaryDocument | None = None
    ticker_reference: DatedTickerReference | None = None

    def __post_init__(self) -> None:
        """Validate construction before exposing the immutable contract."""
        _validate_run_or_request_id(self.run_id, "run_id")
        _validate_run_or_request_id(self.request_id, "request_id")
        provider = _coerce_enum(Provider, self.provider)
        scope = _coerce_enum(Scope, self.scope)
        if scope not in allowed_scopes(provider):
            raise PolicyError("scope is not authorized for provider")
        symbols = _canonicalize_identifiers(
            self.symbols, r"[A-Z0-9][A-Z0-9.\-]{0,31}", "symbols"
        )
        ciks = _canonicalize_ciks(self.ciks)
        _validate_identifiers(provider, symbols, ciks)
        _validate_date_window(self.start_date, self.end_date)
        _validate_targets(self, scope, symbols, ciks)
        object.__setattr__(self, "provider", provider)
        object.__setattr__(self, "scope", scope)
        object.__setattr__(self, "symbols", symbols)
        object.__setattr__(self, "ciks", ciks)
        object.__setattr__(
            self, "cutoff", _normalize_cutoff_to_utc(self.cutoff)
        )


def _validate_document_scope(
    scope: Scope,
    symbols: tuple[str, ...],
    ciks: tuple[str, ...],
    target: SecPrimaryDocument | None,
) -> None:
    if scope is Scope.PRIMARY_FILING_DOCUMENT:
        if (
            type(target) is not SecPrimaryDocument
            or symbols
            or ciks != (target.cik,)
        ):
            raise PolicyError(
                "primary document requires its exact explicit issuer CIK"
            )
    elif target is not None:
        raise PolicyError("unexpected primary document target")


def _validate_targets(
    request: IngestionRequest,
    scope: Scope,
    symbols: tuple[str, ...],
    ciks: tuple[str, ...],
) -> None:
    _validate_document_scope(scope, symbols, ciks, request.primary_document)
    _validate_reference_scope(request, scope, symbols, ciks)


def _validate_reference_scope(
    request: IngestionRequest,
    scope: Scope,
    symbols: tuple[str, ...],
    ciks: tuple[str, ...],
) -> None:
    target = request.ticker_reference
    if scope is not Scope.TICKER_REFERENCE:
        if target is not None:
            raise PolicyError("unexpected dated ticker reference target")
        return
    if (
        type(target) is not DatedTickerReference
        or symbols != (target.symbol,)
        or tuple(request.symbols) != symbols
        or ciks
        or request.start_date != request.end_date
        or request.start_date != target.requested_date
        or request.run_id != target.authorization_id
        or request.request_id != target.request_id
    ):
        raise PolicyError(
            "dated reference request differs from approved target"
        )


@dataclass(frozen=True)
class ValidatedInput:
    """Immutable request/configuration handoff for future acquisition."""

    request: IngestionRequest
    config: ProviderConfig

    def __post_init__(self) -> None:
        """Validate construction before exposing the immutable contract."""
        if not isinstance(self.request, IngestionRequest) or not isinstance(
            self.config, ProviderConfig
        ):
            raise PolicyError("typed request and configuration are required")
        if self.request.provider != self.config.provider:
            raise PolicyError("request/configuration provider mismatch")
        if (
            self.request.ticker_reference is not None
            and self.config.max_attempts != 1
        ):
            raise PolicyError(
                "dated ticker reference requires exactly one attempt"
            )
