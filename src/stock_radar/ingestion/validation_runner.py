"""Offline identity preflight and explicitly authorized Massive validation."""

import argparse
import json
import os
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Never, cast

from stock_radar.ingestion.acquisition.rate_limiting import Clock
from stock_radar.ingestion.acquisition.workflow import Acquirer
from stock_radar.ingestion.contracts.acquisition_policy import (
    AcquisitionPolicy,
)
from stock_radar.ingestion.contracts.acquisition_results import (
    AcquisitionResult,
)
from stock_radar.ingestion.contracts.ingestion_requests import IngestionRequest
from stock_radar.ingestion.contracts.normalization_results import (
    InvalidNormalizationBatchError,
)
from stock_radar.ingestion.contracts.price_bar import SecurityBinding
from stock_radar.ingestion.contracts.provider_config import ProviderConfig
from stock_radar.ingestion.contracts.provider_types import Provider, Scope
from stock_radar.ingestion.contracts.quality_pit import (
    FindingCode,
    QualityClassification,
)
from stock_radar.ingestion.contracts.raw_capture import (
    RawCaptureError,
    RawRunStatus,
)
from stock_radar.ingestion.contracts.security_master import (
    SCHEMA_VERSION as SECURITY_MASTER_SCHEMA_VERSION,
    IdentityEvidence,
    SecurityMaster,
)
from stock_radar.ingestion.normalization.massive_price_bars import (
    normalize_massive_price_bars,
)
from stock_radar.ingestion.normalization.security_master import (
    project_security_binding,
)
from stock_radar.ingestion.persistence.decoding import StoredAssessment
from stock_radar.ingestion.persistence.encoding import candidate_data
from stock_radar.ingestion.persistence.sqlite_store import (
    CanonicalReadError,
    CanonicalWriteError,
    SqliteCanonicalStore,
)
from stock_radar.ingestion.policy.input_policy import validate_input
from stock_radar.ingestion.quality.price_bars import (
    evaluate_verified_price_bar_quality,
)
from stock_radar.ingestion.quality.publication import (
    PublicationPitDecision,
    evaluate_publication_pit,
)
from stock_radar.ingestion.quality.security_master import (
    evaluate_security_master_quality,
)
from stock_radar.ingestion.raw_capture.sqlite_store import SqliteRawStore
from stock_radar.ingestion.raw_capture.workflow import capture_raw
from stock_radar.ingestion.transport.http_transport import (
    Transport,
    UrllibTransport,
)

_DEFAULT_SYMBOLS = ("AAPL", "MSFT", "GOOGL", "BRK.B", "META")
_AUTHORITY_LIMIT = (
    "caller-supplied identity assertions are not independently authenticated"
)


class ValidationError(ValueError):
    """A fixed, safe validation reason."""


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise ValidationError("invalid_arguments")


@dataclass(frozen=True, slots=True)
class SecurityPreflight:
    request: IngestionRequest
    bindings: tuple[SecurityBinding, ...] = field(repr=False)
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class ValidationPlan:
    database: Path = field(repr=False)
    rate: int
    pages: int
    attempts: int
    assertions: tuple[SecurityMaster, ...] = field(repr=False)
    evidence_kind: str
    securities: tuple[SecurityPreflight, ...]

    @property
    def ready(self) -> bool:
        return all(item.reason is None for item in self.securities)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--mode", choices=("preflight", "live"), default="preflight"
    )
    parser.add_argument("--approve-live", action="store_true")
    parser.add_argument("--symbols", nargs="+", default=_DEFAULT_SYMBOLS)
    parser.add_argument("--start", default="2026-01-05")
    parser.add_argument("--end", default="2026-01-16")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--rate", type=int, default=5)
    parser.add_argument("--pages", type=int, default=2)
    parser.add_argument("--attempts", type=int, default=3)
    return parser


def _database_path(path: Path) -> Path:
    absolute = path.absolute()
    if (
        absolute.suffix not in (".sqlite", ".sqlite3")
        or ".." in absolute.parts
    ):
        raise ValidationError("unsafe_database_path")
    if any(parent.is_symlink() for parent in absolute.parents):
        raise ValidationError("unsafe_database_path")
    suffixes = ("", "-wal", "-shm", "-journal")
    if any(_path_occupied(Path(f"{absolute}{suffix}")) for suffix in suffixes):
        raise ValidationError("unsafe_database_path")
    if not absolute.parent.is_dir() or not os.access(
        absolute.parent, os.W_OK | os.X_OK
    ):
        raise ValidationError("unsafe_database_path")
    return absolute


def _path_occupied(path: Path) -> bool:
    return path.exists() or path.is_symlink()


_MANIFEST_FIELDS = frozenset(("evidence_kind", "assertions"))
_ASSERTION_FIELDS = frozenset(
    "security_id provider source_symbol source_identity listing_evidence "
    "exchange currency effective_from effective_to issuer_cik issuer_evidence "
    "schema_version".split()
)
_EVIDENCE_FIELDS = frozenset(
    "authority assertion_id revision evidence_reference effective_from "
    "effective_to open_ended provider".split()
)


def _object(value: object, allowed: frozenset[str]) -> dict[str, object]:
    if type(value) is not dict or value.keys() - allowed:
        raise ValueError("invalid manifest object fields")
    return cast(dict[str, object], value)


def _text(data: dict[str, object], name: str) -> str:
    value = data[name]
    if type(value) is not str:
        raise ValueError("manifest text required")
    return value


def _optional_text(data: dict[str, object], name: str) -> str | None:
    return None if data.get(name) is None else _text(data, name)


def _day(value: str) -> date:
    day = date.fromisoformat(value)
    if day.isoformat() != value:
        raise ValueError("ISO calendar date required")
    return day


def _effective_end(data: dict[str, object]) -> date | None:
    return (
        None
        if data["effective_to"] is None
        else _day(_text(data, "effective_to"))
    )


def _evidence(value: object) -> IdentityEvidence:
    data = _object(value, _EVIDENCE_FIELDS)
    open_ended = data.get("open_ended", False)
    if type(open_ended) is not bool:
        raise ValueError("manifest evidence flag requires a boolean")
    provider = _optional_text(data, "provider")
    return IdentityEvidence(
        _text(data, "authority"),
        _text(data, "assertion_id"),
        _text(data, "revision"),
        _text(data, "evidence_reference"),
        _day(_text(data, "effective_from")),
        _effective_end(data),
        open_ended=open_ended,
        provider=Provider(provider) if provider is not None else None,
    )


def _assertion(value: object) -> SecurityMaster:
    data = _object(value, _ASSERTION_FIELDS)
    issuer = data.get("issuer_evidence")
    record = SecurityMaster(
        _text(data, "security_id"),
        Provider(_text(data, "provider")),
        _text(data, "source_symbol"),
        _text(data, "source_identity"),
        _evidence(data["listing_evidence"]),
        _text(data, "exchange"),
        _text(data, "currency"),
        _day(_text(data, "effective_from")),
        _effective_end(data),
        _optional_text(data, "issuer_cik"),
        _evidence(issuer) if issuer is not None else None,
        schema_version=_schema_version(data),
    )
    _validate_assertion_bounds(record)
    return record


def _schema_version(data: dict[str, object]) -> int:
    value = data.get("schema_version", SECURITY_MASTER_SCHEMA_VERSION)
    if type(value) is not int:
        raise ValueError("manifest schema requires an integer")
    return value


def _validate_assertion_bounds(record: SecurityMaster) -> None:
    (quality,) = evaluate_security_master_quality((record,))
    if quality.classification is QualityClassification.INVALID or any(
        finding.code is FindingCode.IDENTITY_BOUNDS_UNRESOLVED
        for finding in quality.findings
    ):
        raise ValueError("invalid manifest assertion bounds")


def _load_manifest(
    path: Path | None,
) -> tuple[str, tuple[SecurityMaster, ...]]:
    if path is None:
        return "missing", ()
    if path.suffix != ".json" or path.is_symlink():
        raise ValidationError("invalid_identity_manifest")
    if not path.exists():
        return "missing", ()
    if not path.is_file():
        raise ValidationError("invalid_identity_manifest")
    return _read_manifest(path)


def _read_manifest(path: Path) -> tuple[str, tuple[SecurityMaster, ...]]:
    try:
        with path.open(encoding="utf-8") as source:
            manifest = _object(
                json.load(source, object_pairs_hook=_unique_fields),
                _MANIFEST_FIELDS,
            )
        kind = _text(manifest, "evidence_kind")
        assertions = manifest["assertions"]
        if (
            kind not in ("caller-approved", "fixture")
            or type(assertions) is not list
        ):
            raise ValueError("unsupported manifest")
        return kind, tuple(map(_assertion, assertions))
    except FileNotFoundError:
        return "missing", ()
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        raise ValidationError("invalid_identity_manifest") from None


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate manifest field")
    return fields


def _requests(options: argparse.Namespace) -> tuple[IngestionRequest, ...]:
    try:
        start, end = _day(options.start), _day(options.end)
        combined = IngestionRequest(
            "validation",
            "preflight",
            Provider.MASSIVE,
            Scope.MARKET_PRICES,
            start,
            end,
            datetime.now(timezone.utc),
            symbols=tuple(options.symbols),
        )
    except ValueError:
        raise ValidationError("invalid_symbol_or_date_window") from None
    return tuple(
        replace(combined, request_id=f"security-{index}", symbols=(symbol,))
        for index, symbol in enumerate(combined.symbols, 1)
    )


def _resolve(
    request: IngestionRequest,
    assertions: tuple[SecurityMaster, ...],
    kind: str,
) -> SecurityPreflight:
    if kind == "missing":
        return SecurityPreflight(request, (), "missing_identity_manifest")
    day = request.start_date
    bindings: list[SecurityBinding] = []
    while True:
        result = project_security_binding(assertions, request.symbols[0], day)
        binding = result.binding
        if binding is None:
            return SecurityPreflight(request, (), result.status.value)
        bindings.append(binding)
        if (
            binding.effective_to is None
            or binding.effective_to >= request.end_date
        ):
            return SecurityPreflight(request, tuple(bindings))
        day = binding.effective_to + timedelta(days=1)


def preflight(options: argparse.Namespace) -> ValidationPlan:
    """Resolve the inclusive window without creating transport or a database."""
    budget = (options.rate, options.pages, options.attempts)
    if any(
        not 1 <= value <= limit
        for value, limit in zip(budget, (5, 2, 3), strict=True)
    ):
        raise ValidationError("invalid_request_budget")
    requests = _requests(options)
    database = _database_path(options.db)
    kind, assertions = _load_manifest(options.manifest)
    securities = tuple(
        _resolve(request, assertions, kind) for request in requests
    )
    return ValidationPlan(database, *budget, assertions, kind, securities)


def _preflight_report(plan: ValidationPlan) -> list[dict[str, object]]:
    return [
        {
            "symbol": item.request.symbols[0],
            "start": item.request.start_date.isoformat(),
            "end": item.request.end_date.isoformat(),
            "identity": "PASS" if item.reason is None else "BLOCKED",
            "reason": item.reason,
        }
        for item in plan.securities
    ]


def _response_counts(result: AcquisitionResult) -> dict[str, object]:
    return {
        "attempts": result.attempt_count,
        "responses": [
            item.response.status if item.response is not None else None
            for item in result.attempts
        ],
        "validated_pages": result.page_count,
    }


def _readback_matches(
    database: Path,
    write_id: str,
    decisions: tuple[PublicationPitDecision, ...],
) -> bool:
    receipt = SqliteCanonicalStore(database).commit(write_id, decisions)
    reopened = SqliteCanonicalStore(database)
    audit = reopened.read_write(write_id)
    admitted = {
        decision.revision: decision
        for decision in decisions
        if decision.classification is QualityClassification.PIT_UNKNOWN
    }
    snapshots = tuple(map(reopened.read_assessment, audit.assessment_ids))
    return (
        reopened.commit(write_id, decisions) == receipt
        and audit.assessment_ids == receipt.assessment_ids
        and audit.committed_at == receipt.committed_at
        and len(audit.quarantine) == len(decisions) - len(admitted)
        and len(snapshots) == len(admitted)
        and {row.revision for row in snapshots} == set(admitted)
        and all(_matches(row, admitted[row.revision]) for row in snapshots)
    )


def _matches(row: StoredAssessment, expected: PublicationPitDecision) -> bool:
    disposition = row.disposition
    return (
        candidate_data(row.candidate)
        == candidate_data(expected.quality.candidate)
        and disposition.quality.findings == expected.findings
        and disposition.quality.recorded_provenance
        is expected.quality.provenance
        and disposition.classification is expected.classification
        and disposition.reason is expected.reason
        and disposition.available_at is None
    )


def _classify(
    plan: ValidationPlan,
    item: SecurityPreflight,
    raw: SqliteRawStore,
    report: dict[str, object],
) -> tuple[PublicationPitDecision, ...]:
    request = item.request
    result = normalize_massive_price_bars(
        raw, request.run_id, request.request_id, item.bindings
    )
    report["normalized_records"] = len(result.bars)
    report["mapping_issues"] = len(result.issues)
    if result.issues:
        raise ValidationError("normalization_issues")
    return tuple(
        evaluate_publication_pit(
            evaluate_verified_price_bar_quality(bar, raw, plan.assertions)
        )
        for bar in result.bars
    )


def _persist(
    plan: ValidationPlan,
    item: SecurityPreflight,
    decisions: tuple[PublicationPitDecision, ...],
    report: dict[str, object],
) -> None:
    dispositions = tuple(decision.classification for decision in decisions)
    invalid = dispositions.count(QualityClassification.INVALID)
    unknown = dispositions.count(QualityClassification.PIT_UNKNOWN)
    report["quality"] = {"INVALID": invalid, "PIT_UNKNOWN": unknown}
    if invalid + unknown != len(decisions) or any(
        decision.available_at is not None for decision in decisions
    ):
        raise ValidationError("unexpected_publication_disposition")
    matches = _readback_matches(
        plan.database, item.request.request_id, decisions
    )
    report.update(
        canonical_assessments=unknown,
        quarantined=invalid,
        readback_matches=matches,
    )
    if not matches or invalid:
        raise ValidationError(
            "invalid_quality" if matches else "readback_mismatch"
        )


def _run_security(
    plan: ValidationPlan,
    item: SecurityPreflight,
    acquirer: Acquirer,
    config: ProviderConfig,
    raw: SqliteRawStore,
    report: dict[str, object],
) -> None:
    request = item.request
    result = acquirer.acquire(
        validate_input(request, {Provider.MASSIVE: config})
    )
    report.update(_response_counts(result))
    receipt = capture_raw(result, raw)
    report.update(
        raw_payloads=len(receipt.raw_payload_ids),
        raw_status=receipt.status.value,
    )
    if receipt.status is not RawRunStatus.COMPLETE:
        raise ValidationError(
            result.error.value if result.error else "incomplete_raw_capture"
        )
    decisions = _classify(plan, item, raw, report)
    if not decisions:
        report.update(status="BLOCKED", reason="empty_source")
        return
    _persist(plan, item, decisions, report)
    report.update(status="PASS", reason=None)


def _reserve_database(path: Path) -> None:
    os.close(
        os.open(
            _database_path(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
        )
    )


def _run_validation(
    plan: ValidationPlan,
    config: ProviderConfig,
    transport: Transport,
    clock: Clock | None = None,
) -> list[dict[str, object]]:
    """Execute the approved stages. Tests supply a scripted transport."""
    if not plan.ready:
        raise ValidationError("identity_preflight_blocked")
    if (config.provider, config.requests_per_minute, config.max_attempts) != (
        Provider.MASSIVE,
        plan.rate,
        plan.attempts,
    ):
        raise ValidationError("validation_budget_mismatch")
    _reserve_database(plan.database)
    raw = SqliteRawStore(plan.database)
    acquirer = Acquirer(
        transport, AcquisitionPolicy(max_pages=plan.pages), clock
    )
    return _run_batch(plan, config, raw, acquirer)


def _run_batch(
    plan: ValidationPlan,
    config: ProviderConfig,
    raw: SqliteRawStore,
    acquirer: Acquirer,
) -> list[dict[str, object]]:
    reports = _preflight_report(plan)
    for report in reports:
        report.update(status="DEFERRED", reason="stopped_before_security")
    for item, report in zip(plan.securities, reports, strict=True):
        try:
            _run_security(plan, item, acquirer, config, raw, report)
        except ValidationError as failure:
            report.update(status="FAIL", reason=str(failure))
        except (
            RawCaptureError,
            InvalidNormalizationBatchError,
            CanonicalReadError,
            CanonicalWriteError,
            OSError,
            ValueError,
        ):
            report.update(status="FAIL", reason="pipeline_validation_failed")
        if report["status"] != "PASS":
            break
    return reports


def _live_config(plan: ValidationPlan) -> ProviderConfig:
    return ProviderConfig(
        Provider.MASSIVE,
        plan.rate,
        api_key=os.environ.get("MASSIVE_API_KEY"),
        max_attempts=plan.attempts,
    )


def _report(
    status: str, rows: list[dict[str, object]], reason: str | None = None
) -> None:
    print(
        json.dumps(
            {
                "status": status,
                "reason": reason,
                "authority_limitation": _AUTHORITY_LIMIT,
                "securities": rows,
            },
            sort_keys=True,
        )
    )


def _dispatch(options: argparse.Namespace, plan: ValidationPlan) -> int:
    rows = _preflight_report(plan)
    if not plan.ready:
        _report("BLOCKED", rows, "identity_preflight_blocked")
        return 2
    if options.mode == "preflight":
        reason = (
            "fixture_evidence_only"
            if plan.evidence_kind == "fixture"
            else None
        )
        _report("PASS", rows, reason)
        return 0
    if not options.approve_live or plan.evidence_kind != "caller-approved":
        _report(
            "BLOCKED",
            rows,
            "live_approval_and_caller_approved_evidence_required",
        )
        return 2
    return _execute_live(plan)


def _execute_live(plan: ValidationPlan) -> int:
    try:
        config = _live_config(plan)
    except ValueError:
        _report(
            "BLOCKED",
            _preflight_report(plan),
            "invalid_or_missing_provider_configuration",
        )
        return 2
    rows = _run_validation(plan, config, UrllibTransport(allow_live=True))
    status = _batch_status(rows)
    _report(status, rows)
    return {"PASS": 0, "BLOCKED": 2, "FAIL": 1}[status]


def _batch_status(rows: list[dict[str, object]]) -> str:
    if any(row["status"] == "FAIL" for row in rows):
        return "FAIL"
    return (
        "PASS" if all(row["status"] == "PASS" for row in rows) else "BLOCKED"
    )


def main(argv: list[str] | None = None) -> int:
    try:
        options = _parser().parse_args(argv)
        return _dispatch(options, preflight(options))
    except ValidationError as error:
        _report("BLOCKED", [], str(error))
        return 2
    except (
        OSError,
        ValueError,
        RawCaptureError,
        CanonicalWriteError,
        CanonicalReadError,
    ):
        _report("FAIL", [], "validation_setup_failed")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
