"""Pure identifier, date-window and UTC cutoff validation."""

import re
from datetime import date, datetime, timezone
from stock_radar.ingestion.contracts.errors import PolicyError
from stock_radar.ingestion.contracts.provider_types import Provider


def _canonicalize_identifiers(
    values: object, pattern: str, name: str
) -> tuple[str, ...]:
    """Validate identifier syntax and deduplicate in first-seen order."""
    if not isinstance(values, (tuple, list)):
        raise PolicyError(f"{name} must be a list or tuple")
    identifiers: list[str] = []
    for value in values:
        if not isinstance(value, str) or not re.fullmatch(pattern, value):
            raise PolicyError(f"invalid {name}")
        identifiers.append(value)
    return tuple(dict.fromkeys(identifiers))


def _validate_run_or_request_id(value: str, name: str) -> None:
    """Require a bounded ASCII identifier suitable for run provenance."""
    pattern = r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}"
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise PolicyError(f"invalid {name}")


def _canonicalize_ciks(values: tuple[str, ...]) -> tuple[str, ...]:
    """Return positive ten-digit CIKs without duplicate identities."""
    ciks = _canonicalize_identifiers(values, r"[0-9]{1,10}", "ciks")
    if any(int(cik) == 0 for cik in ciks):
        raise PolicyError("CIK must be positive")
    return tuple(dict.fromkeys(cik.zfill(10) for cik in ciks))


def _validate_identifiers(
    provider: Provider, symbols: tuple[str, ...], ciks: tuple[str, ...]
) -> None:
    """Require identifiers usable by the explicitly selected provider."""
    if not symbols and not ciks:
        raise PolicyError("symbols or CIKs are required")
    if provider != Provider.SEC_EDGAR and not symbols:
        raise PolicyError("market and fundamentals requests require symbols")


def _validate_date_window(start_date: date, end_date: date) -> None:
    """Validate an inclusive date window independently of availability."""
    if type(start_date) is not date or type(end_date) is not date:
        raise PolicyError("window requires date values")
    if start_date > end_date:
        raise PolicyError("window is reversed")


def _normalize_cutoff_to_utc(cutoff: datetime) -> datetime:
    """Normalize an aware cutoff, rejecting unrepresentable UTC values."""
    if not isinstance(cutoff, datetime) or cutoff.utcoffset() is None:
        raise PolicyError("cutoff requires a timezone-aware datetime")
    try:
        return cutoff.astimezone(timezone.utc)
    except OverflowError:
        raise PolicyError("cutoff exceeds the UTC datetime range") from None
