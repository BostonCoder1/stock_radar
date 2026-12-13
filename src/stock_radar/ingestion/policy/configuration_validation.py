"""Provider authentication and execution-budget validation."""

from stock_radar.ingestion.contracts.errors import PolicyError
from stock_radar.ingestion.contracts.provider_types import Provider


def _validate_positive_integer(value: int, name: str) -> None:
    """Reject nonpositive budgets and noninteger values, including bool."""
    if type(value) is not int or value <= 0:
        raise PolicyError(f"{name} must be a positive integer")


def _reject_authentication_controls(value: str | None) -> None:
    """Reject header control characters without exposing authentication values."""
    if isinstance(value, str) and any(
        ord(character) < 32 or ord(character) == 127 for character in value
    ):
        raise PolicyError("authentication must not contain control characters")


def _validate_authentication(
    provider: Provider, api_key: str | None, user_agent: str | None
) -> None:
    """Enforce the authentication fields belonging to the provider."""
    _reject_authentication_controls(api_key)
    _reject_authentication_controls(user_agent)
    if provider == Provider.SEC_EDGAR:
        if api_key is not None:
            raise PolicyError(
                "SEC uses an identifying user-agent, not an API key"
            )
        if not isinstance(user_agent, str) or not user_agent.strip():
            raise PolicyError("SEC user-agent is required")
    else:
        if not isinstance(api_key, str) or not api_key.strip():
            raise PolicyError("provider API key is required")
        if user_agent is not None:
            raise PolicyError("user-agent configuration is specific to SEC")
