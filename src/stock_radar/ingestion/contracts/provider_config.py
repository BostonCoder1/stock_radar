"""Immutable provider authentication and execution configuration."""

from dataclasses import dataclass, field
from stock_radar.ingestion.contracts.provider_types import Provider
from stock_radar.ingestion.policy.configuration_validation import (
    _validate_positive_integer,
    _validate_authentication,
)
from stock_radar.ingestion.policy.provider_policy import _coerce_enum


@dataclass(frozen=True)
class ProviderConfig:
    """Provider policy with caller-supplied environment credentials."""

    provider: Provider
    requests_per_minute: int
    api_key: str | None = field(default=None, repr=False)
    user_agent: str | None = field(default=None, repr=False)
    max_attempts: int = 3

    def __post_init__(self) -> None:
        """Validate construction before exposing the immutable contract."""
        provider = _coerce_enum(Provider, self.provider)
        _validate_positive_integer(
            self.requests_per_minute, "requests_per_minute"
        )
        _validate_positive_integer(self.max_attempts, "max_attempts")
        _validate_authentication(provider, self.api_key, self.user_agent)
        object.__setattr__(self, "provider", provider)
