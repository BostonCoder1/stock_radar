"""Validate configuration mappings and select the explicit provider handoff."""

from collections.abc import Mapping
from stock_radar.ingestion.contracts.errors import PolicyError
from stock_radar.ingestion.contracts.provider_types import Provider
from stock_radar.ingestion.contracts.provider_config import ProviderConfig
from stock_radar.ingestion.contracts.ingestion_requests import (
    IngestionRequest,
    ValidatedInput,
)
from stock_radar.ingestion.policy.provider_policy import _coerce_enum


def validate_input(
    request: IngestionRequest,
    configs: Mapping[Provider | str, ProviderConfig],
) -> ValidatedInput:
    """Validate configuration entries and select the explicit provider."""
    if not isinstance(request, IngestionRequest):
        raise PolicyError("typed request is required")
    if not isinstance(configs, Mapping):
        raise PolicyError("provider configurations must be a mapping")
    for provider_key, provider_config in configs.items():
        provider = _coerce_enum(Provider, provider_key)
        if (
            not isinstance(provider_config, ProviderConfig)
            or provider_config.provider != provider
        ):
            raise PolicyError("invalid provider configuration entry")
    try:
        provider_config = configs[request.provider]
    except KeyError:
        raise PolicyError("requested provider is not configured") from None
    return ValidatedInput(request, provider_config)
