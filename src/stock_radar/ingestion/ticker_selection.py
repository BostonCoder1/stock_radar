"""Resolve explicitly selected symbols from verified local provider evidence."""

import csv
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
import json
from pathlib import Path
import re
from typing import Mapping

from stock_radar.ingestion.contracts.provider_types import Provider, Scope
from stock_radar.ingestion.raw_capture.sqlite_store import (
    ArchivedRawRun,
    read_raw_archive,
)


@dataclass(frozen=True)
class TickerSelection:
    symbol: str
    mic: str
    status: str
    security_type: str | None = None
    cik: str | None = None
    reference_payloads: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Reference:
    mic: str
    currency: str
    security_type: str
    cik: str | None
    share_class_figi: str
    composite_figi: str
    payload: str


def _normalize_ticker(value: str) -> str:
    ticker = value.strip()
    if not ticker.isascii() or not re.fullmatch(
        r"[A-Z][A-Z0-9.-]{0,15}", ticker.upper()
    ):
        raise ValueError("expected a nonblank valid ticker symbol")
    return ticker.upper()


def normalize_tickers(
    values: list[str], ticker_file: Path | None = None
) -> tuple[str, ...]:
    symbols = [_normalize_ticker(value) for value in values]
    if ticker_file is not None:
        symbols.extend(_csv_tickers(ticker_file))
    if not symbols:
        raise ValueError("valid ticker symbols are required")
    return tuple(dict.fromkeys(symbols))


def _utf8_lines(path: Path) -> Iterator[str]:
    with path.open("rb") as stream:
        for row, line in enumerate(stream, 1):
            try:
                yield line.decode("utf-8-sig" if row == 1 else "utf-8")
            except UnicodeDecodeError:
                raise ValueError(f"{path}: row {row}: invalid UTF-8") from None


def _csv_tickers(path: Path) -> Iterator[str]:
    reader = csv.reader(_utf8_lines(path), strict=True)
    row = 1
    try:
        header = next(reader, [])
        column = _ticker_column(path, header)
        row = reader.line_num + 1
        values = 0
        for cells in reader:
            yield _csv_ticker(path, row, cells, len(header), column)
            values += 1
            row = reader.line_num + 1
        if not values:
            raise ValueError(f"{path}: row {row}: expected a ticker data row")
    except csv.Error as error:
        raise ValueError(
            f"{path}: row {row}: malformed CSV: {error}"
        ) from None


def _ticker_column(path: Path, header: list[str]) -> int:
    if header.count("ticker") != 1:
        raise ValueError(
            f'{path}: row 1: expected exactly one "ticker" column'
        )
    return header.index("ticker")


def _csv_ticker(
    path: Path, row: int, cells: list[str], width: int, column: int
) -> str:
    if len(cells) != width:
        raise ValueError(f"{path}: row {row}: expected {width} CSV fields")
    try:
        return _normalize_ticker(cells[column])
    except ValueError as error:
        raise ValueError(f"{path}: row {row}: {error}") from None


def resolve_tickers(
    symbols: tuple[str, ...],
    roster: Mapping[str, str],
    archives: tuple[Path, ...],
    through: date,
    venue: str | None,
) -> tuple[TickerSelection, ...]:
    references = _read_references(symbols, archives, through)
    return tuple(
        _resolve(symbol, references[symbol], roster.get(symbol), venue)
        for symbol in symbols
    )


def _read_references(
    symbols: tuple[str, ...],
    archives: tuple[Path, ...],
    through: date,
) -> dict[str, list[_Reference]]:
    results: dict[str, list[_Reference]] = {symbol: [] for symbol in symbols}
    for archive in sorted(set(archives)):
        for run in read_raw_archive(archive):
            target = run.request.ticker_reference
            if (
                target is None
                or target.symbol not in results
                or target.requested_date > through
            ):
                continue
            reference = _captured_reference(run, target.symbol)
            if reference is not None:
                results[target.symbol].append(reference)
    return results


def _captured_reference(run: ArchivedRawRun, symbol: str) -> _Reference | None:
    if (
        run.request.provider is not Provider.MASSIVE
        or run.request.scope is not Scope.TICKER_REFERENCE
        or run.batch is None
    ):
        return None
    (payload,) = run.batch.payloads
    return _reference(
        json.loads(payload.response.body)["results"],
        symbol,
        payload.reference.raw_payload_id,
    )


def _reference(
    record: dict[str, object], symbol: str, payload: str
) -> _Reference:
    mic = record.get("primary_exchange")
    currency = record.get("currency_name")
    kind = record.get("type")
    if (
        record.get("ticker") != symbol
        or not isinstance(mic, str)
        or not isinstance(currency, str)
    ):
        raise ValueError(f"{symbol}: invalid archived reference context")
    if not isinstance(kind, str):
        raise ValueError(f"{symbol}: missing archived security classification")
    return _Reference(
        mic,
        currency.upper(),
        kind,
        _reference_text(record.get("cik")) or None,
        _reference_text(record.get("share_class_figi")),
        _reference_text(record.get("composite_figi")),
        payload,
    )


def _reference_text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _resolve(
    symbol: str,
    references: list[_Reference],
    configured_mic: str | None,
    venue: str | None,
) -> TickerSelection:
    markets = {r.mic for r in references} | (
        {configured_mic} if configured_mic else set()
    )
    if venue is not None:
        markets.add(venue)
    if len(markets) != 1 or not markets <= {"XNAS", "XNYS", "ARCX"}:
        raise ValueError(
            f"{symbol}: one matching approved calendar venue required"
        )
    mic = next(iter(markets))
    if not references:
        return TickerSelection(symbol, mic, "RAW_ONLY_CALENDAR_APPROVAL")
    if any(
        r.currency != "USD" or r.security_type not in ("CS", "ETF")
        for r in references
    ):
        raise ValueError(
            f"{symbol}: unsupported reference currency or security type"
        )
    return _reference_selection(symbol, mic, references)


def _reference_selection(
    symbol: str, mic: str, references: list[_Reference]
) -> TickerSelection:
    identities = {
        (r.security_type, r.cik, r.share_class_figi, r.composite_figi)
        for r in references
    }
    payloads = tuple(sorted({r.payload for r in references}))
    if len(identities) != 1:
        return TickerSelection(
            symbol,
            mic,
            "REFERENCE_CONFLICT_RAW_ONLY",
            reference_payloads=payloads,
        )
    kind, cik, share, composite = next(iter(identities))
    status = (
        "REFERENCE_POINTS_ONLY"
        if share and composite
        else "IDENTIFIERS_INCOMPLETE"
    )
    return TickerSelection(symbol, mic, status, kind, cik, payloads)
