"""Explicit historical research eligibility, separate from certification."""

from __future__ import annotations

from datetime import date, datetime, timezone
from enum import StrEnum
from typing import Any, Iterable

LABEL = "HISTORICAL_RESEARCH_ASSUMED_PIT"
Record = dict[str, Any]


class HistoricalPolicy(StrEnum):
    STRICT = "strict"
    RESEARCH = "research"


class ResearchEvidenceError(ValueError):
    """Evidence cannot safely enter a historical research decision."""


def utc_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return result.astimezone(timezone.utc) if result.tzinfo else None


def eligible(
    row: Record,
    cutoff: datetime,
    policy: HistoricalPolicy,
    *,
    financial: bool = False,
) -> bool:
    """Availability and identity are required even under research assumptions."""
    if cutoff.tzinfo is None:
        raise ValueError("timezone-aware decision timestamp required")
    status: object
    fields: tuple[str, ...]
    if policy is HistoricalPolicy.STRICT:
        # A research annotation is never a certificate. Retain canonical authority.
        status = str(row.get("pit_status", "")).lower()
        known = utc_timestamp(row.get("available_at"))
        identity = row.get("identity_status") in (
            "binding_verified",
            "historical_verified",
        )
    else:
        status = row.get("research_pit_status")
        known = utc_timestamp(row.get("research_available_at"))
        identity = row.get("research_identity_status") in (
            "IDENTITY_VERIFIED",
            "IDENTITY_ASSUMED",
        )
    permitted = (
        {"pit_eligible"}
        if policy is HistoricalPolicy.STRICT
        else {"PIT_VERIFIED", "PIT_ASSUMED"}
    )
    if (
        not isinstance(status, str)
        or status not in permitted
        or known is None
        or known > cutoff
        or not identity
    ):
        return False
    if not row.get("research_security_id") or not row.get("research_ticker"):
        return False
    if financial:
        begin = utc_timestamp(row.get("research_valid_from"))
        end = utc_timestamp(row.get("research_valid_to"))
        if (
            begin is None
            or begin > cutoff
            or row.get("research_valid_to") is not None
            and (end is None or cutoff >= end)
        ):
            return False
        if not row.get("issuer_cik") or row.get("issuer_cik") != row.get(
            "research_issuer_cik"
        ):
            return False
        fields = ("filing_date", "period_end")
    else:
        if row.get("ticker") != row.get("research_ticker"):
            return False
        if row.get("identity_status") == "binding_verified" and row.get(
            "security_id"
        ) != row.get("research_security_id"):
            return False
        fields = ("session_date",)
        session = utc_timestamp(row.get("research_session_at"))
        if session is None or session > cutoff or session > known:
            return False
        day = row.get("session_date")
        first, until = row.get("research_valid_from"), row.get(
            "research_valid_to"
        )
        if (
            not isinstance(day, str)
            or not isinstance(first, str)
            or day < first
        ):
            return False
        if until is not None and (not isinstance(until, str) or day >= until):
            return False
    try:
        return all(
            isinstance(row.get(name), str)
            and date.fromisoformat(row[name]) <= cutoff.date()
            for name in fields
        )
    except ValueError:
        return False


def unique_revisions(
    rows: Iterable[Record], *, financial: bool = False
) -> list[Record]:
    """Reject concurrently eligible revisions instead of choosing arbitrary rows."""
    selected: dict[tuple[Any, ...], Record] = {}
    for row in rows:
        names = (
            (
                "issuer_cik",
                "taxonomy",
                "concept",
                "unit",
                "period_kind",
                "research_period_type",
                "period_start",
                "period_end",
            )
            if financial
            else ("research_security_id", "session_date")
        )
        key = tuple(row.get(name) for name in names)
        old = selected.get(key)
        signature_fields = (
            ("value", "source_revision_fingerprint")
            if financial
            else (
                "open",
                "high",
                "low",
                "close",
                "volume",
                "source_revision_fingerprint",
            )
        )
        if old is not None and any(
            old.get(name) != row.get(name) for name in signature_fields
        ):
            raise ResearchEvidenceError(
                "conflicting_financial_revisions"
                if financial
                else "conflicting_price_revisions"
            )
        if old is None:
            selected[key] = row
    return list(selected.values())


def select_rows(
    rows: Iterable[Record],
    cutoff: datetime,
    policy: HistoricalPolicy,
    *,
    financial: bool = False,
) -> list[Record]:
    return unique_revisions(
        (
            row
            for row in rows
            if eligible(row, cutoff, policy, financial=financial)
        ),
        financial=financial,
    )
