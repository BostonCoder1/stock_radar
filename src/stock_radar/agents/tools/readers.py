"""Typed reads for tool-authorized requests only."""

from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from decimal import Decimal

from stock_radar.ingestion.daily_ingestion import DATABASE
from stock_radar.ingestion.persistence.financial_readback import (
    FinancialFilter,
    FilingRow,
    FinancialPeriodRow,
    read_financial_facts,
    read_financial_periods,
    read_sec_filings,
)
from stock_radar.ingestion.persistence.price_readback import (
    PriceAccessError,
    PriceAccessPolicy,
    PriceObservation,
    PriceSeries,
    read_prices,
)

from .contracts import (
    ErrorCode,
    FilingArgs,
    FinancialArgs,
    Limitation,
    PriceArgs,
    PriceRow,
    Provenance,
    ReadRows,
    ReadTarget,
    RejectedRead,
)
from .sources import price_source_identity, readonly, verify_sec_rows


def _facts(
    db: Path,
    cik: str,
    args: FinancialArgs,
    cutoff: datetime | None,
) -> tuple[FinancialPeriodRow, ...]:
    rows = read_financial_periods(db, cik, concept=args.concept, as_of=cutoff)
    if not isinstance(rows, tuple) or not all(
        type(row) is FinancialPeriodRow for row in rows
    ):
        raise RejectedRead(ErrorCode.MALFORMED_RESULT)
    if args.unit is None and args.revision_id is None:
        return rows
    selection = FinancialFilter(
        concept=args.concept, unit=args.unit, revision_id=args.revision_id
    )
    exact = read_financial_facts(db, cik, selection, as_of=cutoff)
    ids = {row.observation_id for row in exact}
    matched = tuple(row for row in rows if row.observation_id in ids)
    if len(matched) != len(exact):
        raise RejectedRead(ErrorCode.MALFORMED_RESULT)
    return matched


def _filings(
    db: Path,
    cik: str,
    args: FilingArgs,
    cutoff: datetime | None,
) -> tuple[FilingRow, ...]:
    rows = read_sec_filings(
        db, cik, args.accession, as_of=cutoff, revision_id=args.revision_id
    )
    if not isinstance(rows, tuple) or not all(
        type(row) is FilingRow for row in rows
    ):
        raise RejectedRead(ErrorCode.MALFORMED_RESULT)
    return tuple(
        row for row in rows if args.form is None or row.form_type == args.form
    )


def read_sec(
    db: Path,
    target: ReadTarget,
    args: FinancialArgs | FilingArgs,
    cutoff: datetime | None,
) -> ReadRows:
    cik = target.issuer_cik
    if cik is None:
        raise RejectedRead(ErrorCode.IDENTITY_UNRESOLVED)
    rows = _sec_selection(db, cik, args, cutoff)
    if not rows:
        if cutoff is not None and _has_archive_match(db, cik, args):
            raise RejectedRead(ErrorCode.PIT_INELIGIBLE)
        raise RejectedRead(_missing(args.revision_id))
    _check_size(tuple(row.observation_id for row in rows), args.limit)
    for row in rows:
        _check_sec_row(row, target, args, cutoff)
    provenance = verify_sec_rows(db, rows)
    _check_provenance(rows, provenance, "sec_edgar")
    return ReadRows(rows, provenance, limitations=_sec_limits(rows))


def _sec_selection(
    db: Path,
    cik: str,
    args: FinancialArgs | FilingArgs,
    cutoff: datetime | None,
) -> tuple[FinancialPeriodRow | FilingRow, ...]:
    if isinstance(args, FinancialArgs):
        return _facts(db, cik, args, cutoff)
    return _filings(db, cik, args, cutoff)


def _has_archive_match(
    db: Path, cik: str, args: FinancialArgs | FilingArgs
) -> bool:
    if isinstance(args, FinancialArgs):
        return bool(_facts(db, cik, args, None))
    return bool(_filings(db, cik, args, None))


def _missing(revision_id: str | None) -> ErrorCode:
    return (
        ErrorCode.REVISION_UNAVAILABLE
        if revision_id is not None
        else ErrorCode.EVIDENCE_UNAVAILABLE
    )


def _check_size(ids: tuple[str, ...], limit: int) -> None:
    if len(ids) > limit:
        raise RejectedRead(ErrorCode.RESULT_LIMIT)
    if not all(isinstance(item, str) and item for item in ids) or len(
        set(ids)
    ) != len(ids):
        raise RejectedRead(ErrorCode.MALFORMED_RESULT)


def _check_sec_row(
    row: FinancialPeriodRow | FilingRow,
    target: ReadTarget,
    args: FinancialArgs | FilingArgs,
    cutoff: datetime | None,
) -> None:
    if row.issuer_cik != target.issuer_cik:
        raise RejectedRead(ErrorCode.TARGET_MISMATCH)
    if args.revision_id is not None and row.revision_id != args.revision_id:
        raise RejectedRead(ErrorCode.REVISION_UNAVAILABLE)
    _check_pit(row.pit_status, row.available_at, cutoff)
    if type(row.filing_date) is not date:
        raise RejectedRead(ErrorCode.MALFORMED_RESULT)
    if cutoff is not None and row.filing_date > cutoff.date():
        raise RejectedRead(ErrorCode.PIT_INELIGIBLE)
    if isinstance(row, FinancialPeriodRow) and isinstance(args, FinancialArgs):
        _check_fact(row, target, args, cutoff)
    elif isinstance(row, FilingRow) and isinstance(args, FilingArgs):
        _check_filing(row, args)
    else:
        raise RejectedRead(ErrorCode.MALFORMED_RESULT)


def _check_filing(row: FilingRow, args: FilingArgs) -> None:
    if (
        args.accession is not None and row.accession_number != args.accession
    ) or (row.report_date is not None and type(row.report_date) is not date):
        raise RejectedRead(ErrorCode.MALFORMED_RESULT)


def _check_fact(
    row: FinancialPeriodRow,
    target: ReadTarget,
    args: FinancialArgs,
    cutoff: datetime | None,
) -> None:
    if row.security_id not in (None, target.security_id):
        raise RejectedRead(ErrorCode.TARGET_MISMATCH)
    if (
        not isinstance(row.value, Decimal)
        or not row.value.is_finite()
        or not isinstance(row.unit, str)
        or not row.unit
        or (args.unit is not None and row.unit != args.unit)
        or (args.concept is not None and row.concept != args.concept)
    ):
        raise RejectedRead(ErrorCode.MALFORMED_RESULT)
    _check_period(row)
    if cutoff is not None and row.period_end > cutoff.date():
        raise RejectedRead(ErrorCode.PIT_INELIGIBLE)


def _check_period(row: FinancialPeriodRow) -> None:
    if type(row.period_end) is not date or (
        row.period_start is not None
        and (
            type(row.period_start) is not date
            or row.period_start > row.period_end
        )
    ):
        raise RejectedRead(ErrorCode.MALFORMED_RESULT)
    if row.period_type not in (
        "instant",
        "quarter",
        "annual",
        "ytd",
        "unresolved",
    ):
        raise RejectedRead(ErrorCode.MALFORMED_RESULT)


def _check_pit(
    status: str, available_at: datetime | None, cutoff: datetime | None
) -> None:
    if status not in ("pit_unknown", "pit_eligible"):
        raise RejectedRead(ErrorCode.PIT_INELIGIBLE)
    if available_at is not None and (
        not isinstance(available_at, datetime)
        or available_at.utcoffset() != timedelta(0)
    ):
        raise RejectedRead(ErrorCode.MALFORMED_RESULT)
    if cutoff is not None and (
        status != "pit_eligible"
        or available_at is None
        or available_at > cutoff
    ):
        raise RejectedRead(ErrorCode.PIT_INELIGIBLE)
    if (status == "pit_eligible") != (available_at is not None):
        raise RejectedRead(ErrorCode.CORRUPT_PROVENANCE)


def _check_provenance(
    rows: tuple[FinancialPeriodRow | FilingRow, ...],
    references: tuple[Provenance, ...],
    provider: str,
) -> None:
    if len(rows) != len(references):
        raise RejectedRead(ErrorCode.CORRUPT_PROVENANCE)
    for row, ref in zip(rows, references, strict=True):
        if (
            ref.provider != provider
            or ref.observation_id != row.observation_id
            or ref.revision_id != row.revision_id
            or ref.raw_payload_id != row.raw_payload_id
            or ref.pit_status != row.pit_status
            or ref.known_at != row.available_at
        ):
            raise RejectedRead(ErrorCode.CORRUPT_PROVENANCE)


def _sec_limits(
    rows: tuple[FinancialPeriodRow | FilingRow, ...]
) -> tuple[Limitation, ...]:
    limits = []
    if any(row.available_at is None for row in rows):
        limits.append(Limitation.UNKNOWN_AVAILABILITY)
    if any(
        isinstance(row, FinancialPeriodRow)
        and row.fiscal_status == "unresolved"
        for row in rows
    ):
        limits.append(Limitation.UNRESOLVED_FISCAL_PERIOD)
    return tuple(limits)


def read_canonical_prices(
    db: Path,
    target: ReadTarget,
    args: PriceArgs,
    cutoff: datetime | None,
) -> ReadRows:
    if db.resolve() != DATABASE.resolve() or target.ticker is None:
        raise RejectedRead(ErrorCode.IDENTITY_UNRESOLVED)
    try:
        series = read_prices(
            target.ticker,
            args.start,
            args.end,
            PriceAccessPolicy.CANONICAL_ONLY,
            as_of=cutoff.date() if cutoff else None,
            require_pit=cutoff is not None,
            security_id=target.security_id,
            revision_id=args.revision_id,
            adjustment_status=args.adjustment,
        )
    except PriceAccessError as error:
        raise RejectedRead(_price_error(error)) from None
    result = _price_result(series, target, args, cutoff)
    return _attach_price_sources(db, result)


def _attach_price_sources(database: Path, result: ReadRows) -> ReadRows:
    with readonly(database) as conn:
        refs = []
        for ref in result.provenance:
            key, revision, binding = price_source_identity(conn, ref)
            refs.append(
                replace(
                    ref,
                    source_record_key=key,
                    source_revision_fingerprint=revision,
                    binding_id=binding,
                )
            )
    return replace(result, provenance=tuple(refs))


def _price_error(error: PriceAccessError) -> ErrorCode:
    if str(error) == "verified historical publication time unavailable":
        return ErrorCode.PIT_INELIGIBLE
    if str(error) in (
        "range exceeds approved evidence bounds",
        "symbol outside approved universe",
    ):
        return ErrorCode.INVALID_REQUEST
    return ErrorCode.CORRUPT_PROVENANCE


def _price_result(
    series: PriceSeries,
    target: ReadTarget,
    args: PriceArgs,
    cutoff: datetime | None,
) -> ReadRows:
    _check_price_series(series, target)
    expected, missing = series.expected_sessions, series.missing_sessions
    _check_coverage(series, args)
    if not series.observations:
        if args.revision_id is not None or not expected:
            raise RejectedRead(_missing(args.revision_id))
    _check_size(
        tuple(row.observation_id or "" for row in series.observations),
        args.limit,
    )
    pairs = tuple(
        _price_record(row, target, args, cutoff) for row in series.observations
    )
    return _price_coverage(pairs, expected, missing)


def _check_price_series(series: PriceSeries, target: ReadTarget) -> None:
    if (
        type(series) is not PriceSeries
        or series.policy is not PriceAccessPolicy.CANONICAL_ONLY
        or series.symbol != target.ticker
        or series.exchange != target.exchange
        or not isinstance(series.observations, tuple)
    ):
        raise RejectedRead(ErrorCode.MALFORMED_RESULT)


def _price_coverage(
    pairs: tuple[tuple[PriceRow, Provenance], ...],
    expected: tuple[date, ...],
    missing: tuple[date, ...],
) -> ReadRows:
    limits = (Limitation.MISSING_SESSIONS,) if missing else ()
    if any(ref.known_at is None for _, ref in pairs):
        limits += (Limitation.UNKNOWN_AVAILABILITY,)
    return ReadRows(
        tuple(row for row, _ in pairs),
        tuple(ref for _, ref in pairs),
        expected,
        missing,
        limits,
    )


def _check_coverage(series: PriceSeries, args: PriceArgs) -> None:
    expected = series.expected_sessions
    if not isinstance(expected, tuple) or any(
        type(day) is not date or not args.start <= day <= args.end
        for day in expected
    ):
        raise RejectedRead(ErrorCode.MALFORMED_RESULT)
    if not all(type(row) is PriceObservation for row in series.observations):
        raise RejectedRead(ErrorCode.MALFORMED_RESULT)
    seen = tuple(row.session for row in series.observations)
    if (
        expected != tuple(sorted(set(expected)))
        or seen != tuple(sorted(set(seen)))
        or not set(seen) <= set(expected)
        or series.missing_sessions
        != tuple(day for day in expected if day not in seen)
    ):
        raise RejectedRead(ErrorCode.MALFORMED_RESULT)


def _price_record(
    row: PriceObservation,
    target: ReadTarget,
    args: PriceArgs,
    cutoff: datetime | None,
) -> tuple[PriceRow, Provenance]:
    if (
        row.security_id != target.security_id
        or row.symbol != target.ticker
        or row.exchange != target.exchange
    ):
        raise RejectedRead(ErrorCode.TARGET_MISMATCH)
    _check_price_values(row, args)
    _check_pit(row.pit_status.lower(), row.available_at, cutoff)
    return _price_values(row), _price_provenance(row)


def _price_values(row: PriceObservation) -> PriceRow:
    assert row.security_id
    return PriceRow(
        row.session,
        row.symbol,
        row.exchange,
        row.security_id,
        row.open,
        row.high,
        row.low,
        row.close,
        row.volume,
        row.adjustment,
        row.timestamp_ms,
    )


def _price_provenance(row: PriceObservation) -> Provenance:
    assert row.observation_id and row.revision_id
    ref = row.source
    return Provenance(
        ref.source.value,
        row.observation_id,
        row.revision_id,
        ref.raw_payload_id,
        ref.sha256,
        ref.run_id,
        ref.request_id,
        ref.attempt_ordinal,
        str(row.record_index),
        None,
        None,
        row.pit_status,
        row.available_at,
    )


def _check_price_values(row: PriceObservation, args: PriceArgs) -> None:
    if (
        not row.canonical_admitted
        or row.verification_status != "VERIFIED"
        or row.identity_status != "APPROVED_DATE_EFFECTIVE_BINDING"
        or row.adjustment != args.adjustment
        or not row.revision_id
        or not row.observation_id
        or not row.security_id
        or row.source.source.value != "massive"
        or row.source.page.identifier != row.symbol
    ):
        raise RejectedRead(ErrorCode.CORRUPT_PROVENANCE)
    if args.revision_id is not None and row.revision_id != args.revision_id:
        raise RejectedRead(ErrorCode.REVISION_UNAVAILABLE)
    _check_ohlcv(row)


def _check_ohlcv(row: PriceObservation) -> None:
    values = (row.open, row.high, row.low, row.close, row.volume)
    if (
        any(
            not isinstance(value, Decimal) or not value.is_finite()
            for value in values
        )
        or row.low <= 0
        or row.volume < 0
        or row.low > min(row.open, row.close)
        or row.high < max(row.open, row.close)
    ):
        raise RejectedRead(ErrorCode.MALFORMED_RESULT)
