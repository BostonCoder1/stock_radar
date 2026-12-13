"""Resolve current SEC issuer identities for raw acquisition from local evidence."""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from hashlib import sha256
import json
from pathlib import Path
import re

from stock_radar.ingestion.contracts.provider_types import Provider
from stock_radar.ingestion.sec_evidence_plan import (
    CORPORATE_SYMBOLS,
    FilingRegime,
    LocalDocumentEvidence,
    SecEvidencePlan,
    SecEvidencePolicy,
    SecTarget,
    plan_sec_issuer_evidence,
)

SEC_MAPPING_URL = "https://www.sec.gov/files/company_tickers_exchange.json"
_FIELDS = ("cik", "name", "ticker", "exchange")
_TICKER = re.compile(r"[A-Z0-9][A-Z0-9.\-]{0,31}")


@dataclass(frozen=True)
class SecMappingArchive:
    body: Path
    metadata: Path
    approved_sha256: str


@dataclass(frozen=True)
class SecMappingProvenance:
    source_url: str
    sha256: str
    retrieved_at: datetime
    last_modified: datetime | None


@dataclass(frozen=True)
class SecIssuerResolution:
    status: str
    ticker: str
    cik: str | None = None
    issuer_name: str | None = None
    provenance: SecMappingProvenance | None = None
    reason: str | None = None


@dataclass(frozen=True)
class _Issuer:
    cik: str
    name: str


def approved_sec_mapping(evidence: Path) -> SecMappingArchive:
    """Locate the pinned, locally archived official mapping."""
    return SecMappingArchive(
        evidence / "sec-company-tickers-exchange.json",
        evidence / "sec-company-tickers-exchange.metadata.json",
        "d32a0bdcf3627b78ad54445932ff5a2c8b680877a2414e3cf34dae57a2f357f1",
    )


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON fields")
    return fields


def _read_object(data: bytes) -> dict[str, object]:
    payload = json.loads(data, object_pairs_hook=_unique_object)
    if not isinstance(payload, dict):
        raise ValueError("expected JSON object")
    return payload


def _utc(timestamp: datetime) -> datetime:
    if timestamp.utcoffset() != timedelta(0):
        raise ValueError("mapping provenance requires UTC")
    return timestamp


def _last_modified(value: object, retrieved_at: datetime) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("invalid SEC Last-Modified header")
    timestamp = _utc(parsedate_to_datetime(value))
    if timestamp > retrieved_at:
        raise ValueError("source date exceeds retrieval time")
    return timestamp


def _verify_archive(
    archive: SecMappingArchive,
) -> tuple[bytes, SecMappingProvenance]:
    body = archive.body.read_bytes()
    digest = sha256(body).hexdigest()
    meta = _read_object(archive.metadata.read_bytes())
    if digest != archive.approved_sha256 or meta.get("sha256") != digest:
        raise ValueError("SEC mapping checksum mismatch")
    if (
        meta.get("source_url") != SEC_MAPPING_URL
        or meta.get("http_status") != 200
        or meta.get("body_complete") is not True
        or type(meta.get("byte_count")) is not int
        or meta["byte_count"] != len(body)
    ):
        raise ValueError("invalid SEC mapping provenance")
    retrieved = meta.get("retrieved_at_utc")
    if not isinstance(retrieved, str):
        raise ValueError("missing SEC retrieval time")
    utc = _utc(datetime.fromisoformat(retrieved))
    modified = _last_modified(meta.get("source_last_modified"), utc)
    return body, SecMappingProvenance(SEC_MAPPING_URL, digest, utc, modified)


def _validate_row(fields: list[str], row: object) -> tuple[str, _Issuer]:
    if not isinstance(row, list) or len(row) != len(_FIELDS):
        raise ValueError("invalid SEC mapping row")
    values = dict(zip(fields, row, strict=True))
    ticker, cik = values["ticker"], values["cik"]
    name, exchange = values["name"], values["exchange"]
    if (
        not isinstance(ticker, str)
        or _TICKER.fullmatch(ticker.upper()) is None
        or type(cik) is not int
        or not 0 < cik < 10**10
        or not isinstance(name, str)
        or not name.strip()
        or (exchange is not None and not isinstance(exchange, str))
    ):
        raise ValueError("invalid SEC mapping identity")
    return ticker.upper(), _Issuer(f"{cik:010}", name.strip())


def _mapping_rows(body: bytes) -> Iterator[tuple[str, _Issuer]]:
    payload = _read_object(body)
    fields, rows = payload.get("fields"), payload.get("data")
    if (
        not isinstance(fields, list)
        or len(fields) != len(_FIELDS)
        or any(field not in _FIELDS for field in fields)
        or len(set(fields)) != len(_FIELDS)
        or not isinstance(rows, list)
    ):
        raise ValueError("invalid SEC mapping structure")
    for row in rows:
        yield _validate_row(fields, row)


def _matching_rows(body: bytes, ticker: str) -> tuple[_Issuer, ...]:
    return tuple(
        issuer for symbol, issuer in _mapping_rows(body) if symbol == ticker
    )


def _read_matches(
    archive: SecMappingArchive, ticker: str, as_of: datetime
) -> tuple[SecMappingProvenance, tuple[_Issuer, ...]]:
    body, provenance = _verify_archive(archive)
    if provenance.retrieved_at > as_of:
        raise ValueError("SEC mapping was retrieved after the planning time")
    return provenance, _matching_rows(body, ticker)


def _target_block(
    target: SecTarget, ticker: str, verified_equity: bool = False
) -> str | None:
    if ticker == "SPY" or target.regime is FilingRegime.FUND_TRUST:
        return "FUND_PERIODIC_FORMS_OUT_OF_SCOPE"
    if ticker == "XOM":
        return "ISSUER_TRANSITION_UNRESOLVED"
    if ticker not in CORPORATE_SYMBOLS and not verified_equity:
        return "FILING_REGIME_BLOCKED"
    return None


def _normalize_name(name: str) -> str:
    return " ".join(re.findall(r"[A-Z0-9]+", name.upper()))


def _check_identity(
    target: SecTarget, ticker: str, issuers: tuple[_Issuer, ...]
) -> str | None:
    if len({item.cik for item in issuers}) != 1:
        return "CONFLICTING_CIKS"
    if len({_normalize_name(item.name) for item in issuers}) != 1:
        return "CONFLICTING_ISSUER_NAMES"
    approved_ciks = {
        assertion.issuer_cik
        for assertion in target.verified_assertions
        if assertion.provider is Provider.MASSIVE
        and assertion.source_symbol.upper() == ticker
        and assertion.issuer_cik is not None
    }
    if approved_ciks - {issuers[0].cik}:
        return "APPROVED_ISSUER_CONFLICT"
    return None


def _select_issuer(
    target: SecTarget,
    ticker: str,
    snapshots: tuple[tuple[SecMappingProvenance, tuple[_Issuer, ...]], ...],
    as_of: datetime,
    max_age: timedelta,
) -> SecIssuerResolution:
    provenance, current = snapshots[-1]
    if not current:
        return SecIssuerResolution("TICKER_ABSENT", ticker)
    observed = tuple(issuer for _, matches in snapshots for issuer in matches)
    if conflict := _check_identity(target, ticker, observed):
        return SecIssuerResolution(conflict, ticker)
    if (
        as_of - (provenance.last_modified or provenance.retrieved_at)
        >= max_age
    ):
        return SecIssuerResolution("MAPPING_REFRESH_NEEDED", ticker)
    issuer = current[0]
    return SecIssuerResolution(
        "RESOLVED", ticker, issuer.cik, issuer.name, provenance
    )


def _mapping_history(
    mappings: tuple[SecMappingArchive, ...], ticker: str, as_of: datetime
) -> tuple[tuple[SecMappingProvenance, tuple[_Issuer, ...]], ...]:
    snapshots = (_read_matches(item, ticker, as_of) for item in mappings)
    return tuple(
        sorted(
            snapshots, key=lambda item: (item[0].retrieved_at, item[0].sha256)
        )
    )


def resolve_sec_issuer(
    target: SecTarget,
    mappings: tuple[SecMappingArchive, ...],
    *,
    as_of: datetime,
    max_age: timedelta,
    verified_equity: bool = False,
) -> SecIssuerResolution:
    """Use approved archived snapshots as the reusable issuer evidence."""
    ticker = target.symbol.strip().upper()
    if status := _target_block(target, ticker, verified_equity):
        return SecIssuerResolution(status, ticker)
    if not mappings:
        return SecIssuerResolution("MAPPING_EVIDENCE_MISSING", ticker)
    if max_age <= timedelta(0):
        raise ValueError("SEC mapping freshness interval must be positive")
    _utc(as_of)
    try:
        snapshots = _mapping_history(mappings, ticker, as_of)
    except (OSError, ValueError, TypeError, OverflowError) as error:
        reason = (
            "local mapping evidence unreadable"
            if isinstance(error, OSError)
            else str(error)
        )
        return SecIssuerResolution(
            "MAPPING_EVIDENCE_BLOCKED", ticker, reason=reason
        )
    return _select_issuer(target, ticker, snapshots, as_of, max_age)


def plan_sec_ticker_evidence(
    target: SecTarget,
    policy: SecEvidencePolicy,
    archives: tuple[Path, ...],
    mappings: tuple[SecMappingArchive, ...],
    *,
    mapping_max_age: timedelta,
    documents: tuple[LocalDocumentEvidence, ...] = (),
) -> tuple[SecIssuerResolution, SecEvidencePlan]:
    """Resolve a raw issuer and delegate to the existing explicit-CIK planner."""
    resolution = resolve_sec_issuer(
        target, mappings, as_of=policy.as_of, max_age=mapping_max_age
    )
    if resolution.cik is None:
        return resolution, SecEvidencePlan("CIK_IDENTITY_BLOCKED")
    return resolution, plan_sec_issuer_evidence(
        resolution.cik, policy, archives, documents
    )
