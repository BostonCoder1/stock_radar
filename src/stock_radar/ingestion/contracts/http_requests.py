"""Immutable page identities and authenticated wire request contracts."""

from dataclasses import dataclass, field
from datetime import date


@dataclass(frozen=True)
class PageRequest:
    """Credential-free endpoint identity; query tuples preserve provenance."""

    dataset: str
    identifier: str
    url: str
    expected_count: int | None = None
    original_url: str | None = None
    filing_from: date | None = None
    filing_to: date | None = None


@dataclass(frozen=True)
class HttpRequest:
    """Wire request; authentication never appears in its representation."""

    page: PageRequest
    headers: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    secret_query: tuple[tuple[str, str], ...] = field(default=(), repr=False)
