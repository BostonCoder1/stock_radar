"""Test exact PriceBar quality and the verified normalization handoff."""

from contextlib import closing
from dataclasses import FrozenInstanceError, asdict, replace
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
import sqlite3
from typing import cast

import pytest
from acquisition_helpers import (
    FakeClock,
    ScriptedTransport,
    json_response,
    validated_request,
)

from stock_radar.ingestion.acquisition.workflow import Acquirer
from stock_radar.ingestion.contracts.http_requests import PageRequest
from stock_radar.ingestion.contracts.price_bar import (
    PriceBar,
    PriceBarLineage,
    SecurityBinding,
)
from stock_radar.ingestion.contracts.provider_types import Provider
from stock_radar.ingestion.contracts.quality_pit import (
    ClassificationReason,
    FindingCode,
    FindingLocation,
    PriceBarProvenance,
    QualityClassification,
    QualityField,
    QualityFinding,
    QualityPitResult,
    QualitySeverity,
    RecordRevisionRef,
    SourceLineageLocator,
)
from stock_radar.ingestion.contracts.raw_capture import (
    RawBatchUnavailableError,
    RawIntegrityError,
    RawPayloadRef,
)
from stock_radar.ingestion.contracts.security_master import (
    IdentityEvidence,
    SecurityMaster,
)
from stock_radar.ingestion.normalization.massive_price_bars import (
    normalize_massive_price_bars,
)
from stock_radar.ingestion.normalization.security_master import (
    project_security_binding,
)
from stock_radar.ingestion.quality.price_bars import (
    PriceBarQualityContext,
    evaluate_price_bar_quality,
    evaluate_verified_price_bar_quality,
)
from stock_radar.ingestion.raw_capture.sqlite_store import SqliteRawStore
from stock_radar.ingestion.raw_capture.workflow import capture_raw

_DAY = date(2026, 1, 2)
_INGESTED = datetime(2026, 1, 5, tzinfo=timezone.utc)
_STAMP = 1767312000000
_PAYLOAD_ID = "d" * 64
_EVIDENCE_ID = "evidence-v2." + "a" * 64


@pytest.fixture
def lineage() -> PriceBarLineage:
    return PriceBarLineage(
        Provider.MASSIVE,
        "run",
        "request",
        _PAYLOAD_ID,
        0,
        _INGESTED,
        _EVIDENCE_ID,
    )


@pytest.fixture
def bar(lineage: PriceBarLineage) -> PriceBar:
    return PriceBar(
        "security-17",
        "AAPL",
        _DAY,
        _STAMP,
        Decimal("10.125678901234567890123"),
        Decimal("11"),
        Decimal("10"),
        Decimal("10.5"),
        Decimal("0.125"),
        "CAD",
        "v1:" + "b" * 64,
        "c" * 64,
        lineage,
    )


@pytest.fixture
def context() -> PriceBarQualityContext:
    page = PageRequest("daily_bars", "AAPL", "https://example.invalid")
    payload = RawPayloadRef(
        _PAYLOAD_ID,
        "d" * 64,
        100,
        Provider.MASSIVE,
        "run",
        "request",
        1,
        page,
        _INGESTED,
    )
    binding = SecurityBinding(
        "AAPL", "security-17", "XNAS", "CAD", _DAY, _DAY, _EVIDENCE_ID
    )
    return PriceBarQualityContext(payload, binding)


@pytest.mark.parametrize("volume", [Decimal("0"), Decimal("0.125")])
def test_valid_exact_bar_remains_pit_unknown(
    bar: PriceBar,
    context: PriceBarQualityContext,
    volume: Decimal,
) -> None:
    candidate = replace(bar, volume=volume)
    result = evaluate_price_bar_quality(candidate, context)
    assert result.candidate is candidate and candidate.volume is volume
    assert result.findings == ()
    assert result.classification is QualityClassification.PIT_UNKNOWN
    assert result.reasons == (ClassificationReason.PUBLICATION_UNVERIFIED,)
    assert result.available_at is candidate.available_at is None
    assert result.evidence_references == (_EVIDENCE_ID,)
    assert (
        result.revision.source_revision_fingerprint
        == candidate.source_revision_fingerprint
    )
    assert result.policy_version == "price-bar-quality-v1"
    assert result.schema_version == 1


def test_equal_ohlc_is_valid(
    bar: PriceBar, context: PriceBarQualityContext
) -> None:
    equal = replace(bar, open=bar.close, low=bar.close, high=bar.close)
    assert evaluate_price_bar_quality(equal, context).findings == ()


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("low", "0", FindingCode.NONPOSITIVE_PRICE),
        ("open", "-1", FindingCode.NONPOSITIVE_PRICE),
        ("high", "-1", FindingCode.NONPOSITIVE_PRICE),
        ("close", "0", FindingCode.NONPOSITIVE_PRICE),
        ("volume", "-0.1", FindingCode.NEGATIVE_VOLUME),
        ("high", "9", FindingCode.REVERSED_RANGE),
        ("open", "12", FindingCode.PRICE_OUTSIDE_RANGE),
        ("open", "9", FindingCode.PRICE_OUTSIDE_RANGE),
        ("close", "12", FindingCode.PRICE_OUTSIDE_RANGE),
        ("close", "9", FindingCode.PRICE_OUTSIDE_RANGE),
    ],
)
def test_fatal_values_are_reported_without_repair(
    bar: PriceBar,
    context: PriceBarQualityContext,
    field: str,
    value: str,
    code: FindingCode,
) -> None:
    candidate = replace(bar, **{field: Decimal(value)})
    result = evaluate_price_bar_quality(candidate, context)
    assert result.candidate is candidate
    assert result.classification is QualityClassification.INVALID
    assert result.reasons == (ClassificationReason.QUALITY_FAILURE,)
    assert result.available_at is None
    assert (
        QualityFinding(
            code,
            QualitySeverity.ERROR,
            FindingLocation.CANDIDATE,
            QualityField(field),
        )
        in result.findings
    )


@pytest.mark.parametrize("value", [Decimal("NaN"), Decimal("Infinity"), 1.0])
def test_nonfinite_or_nondecimal_values_are_rejected(
    bar: PriceBar,
    context: PriceBarQualityContext,
    value: object,
) -> None:
    with pytest.raises(ValueError, match="finite Decimal"):
        replace(bar, open=value)
    candidate = replace(bar)
    object.__setattr__(candidate, "open", value)
    result = evaluate_price_bar_quality(candidate, context)
    assert result.classification is QualityClassification.INVALID
    assert result.findings[0].code is FindingCode.INVALID_DECIMAL


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("trading_date", date(2026, 1, 3), FindingCode.TRADING_DATE_MISMATCH),
        ("adjustment_policy", "adjusted", FindingCode.INVALID_PRICE_PROFILE),
        ("interval", "intraday", FindingCode.INVALID_PRICE_PROFILE),
        ("lineage", None, FindingCode.INVALID_LINEAGE),
    ],
)
def test_defensive_profile_and_lineage_checks(
    bar: PriceBar,
    field: str,
    value: object,
    code: FindingCode,
) -> None:
    candidate = replace(bar)
    object.__setattr__(candidate, field, value)
    result = evaluate_price_bar_quality(candidate)
    assert result.classification is QualityClassification.INVALID
    assert code in {finding.code for finding in result.findings}


def test_invalid_lineage_provider_is_detected(bar: PriceBar) -> None:
    lineage = replace(bar.lineage)
    with pytest.raises(ValueError, match="Massive lineage"):
        replace(lineage, provider=Provider.SEC_EDGAR)
    object.__setattr__(lineage, "provider", Provider.SEC_EDGAR)
    result = evaluate_price_bar_quality(replace(bar, lineage=lineage))
    assert result.classification is QualityClassification.INVALID
    assert result.findings[0].code is FindingCode.INVALID_LINEAGE


def test_missing_context_warns_even_with_qualified_reference(
    bar: PriceBar,
) -> None:
    result = evaluate_price_bar_quality(bar)
    assert result.classification is QualityClassification.PIT_UNKNOWN
    assert tuple(f.code for f in result.findings) == (
        FindingCode.BINDING_CONTEXT_MISSING,
        FindingCode.RAW_CONTEXT_MISSING,
    )
    assert all(f.severity is QualitySeverity.WARNING for f in result.findings)


def test_unsupported_context_does_not_invalidate_candidate(
    bar: PriceBar,
    context: PriceBarQualityContext,
) -> None:
    assert context.binding is not None
    binding = replace(context.binding, evidence_reference="legacy-reference")
    unsupported = PriceBarQualityContext(
        cast(RawPayloadRef, object()), binding
    )
    result = evaluate_price_bar_quality(bar, unsupported)
    assert result.classification is QualityClassification.PIT_UNKNOWN
    assert tuple(f.code for f in result.findings) == (
        FindingCode.BINDING_CONTEXT_UNSUPPORTED,
        FindingCode.RAW_CONTEXT_UNSUPPORTED,
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("raw_payload_id", "e" * 64),
        ("run_id", "different"),
        ("request_id", "different"),
        ("source", Provider.SEC_EDGAR),
        ("retrieved_at", datetime(2026, 1, 6, tzinfo=timezone.utc)),
        (
            "page",
            PageRequest("daily_bars", "OTHER", "https://example.invalid"),
        ),
    ],
)
def test_verified_payload_mismatch_is_fatal(
    bar: PriceBar,
    context: PriceBarQualityContext,
    field: str,
    value: object,
) -> None:
    assert context.payload is not None
    payload = replace(context.payload, **{field: value})
    result = evaluate_price_bar_quality(bar, replace(context, payload=payload))
    assert result.classification is QualityClassification.INVALID
    assert result.findings[0].code is FindingCode.RAW_LINEAGE_MISMATCH


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("security_id", "different"),
        ("source_symbol", "OTHER"),
        ("currency", "USD"),
        ("evidence_reference", "evidence-v2." + "b" * 64),
    ],
)
def test_proven_binding_mismatch_is_fatal(
    bar: PriceBar,
    context: PriceBarQualityContext,
    field: str,
    value: str,
) -> None:
    assert context.binding is not None
    binding = replace(context.binding, **{field: value})
    result = evaluate_price_bar_quality(bar, replace(context, binding=binding))
    assert result.classification is QualityClassification.INVALID
    assert result.findings[0].code is FindingCode.BINDING_MISMATCH


def test_binding_must_cover_trading_date(
    bar: PriceBar, context: PriceBarQualityContext
) -> None:
    assert context.binding is not None
    later = date(2026, 1, 3)
    binding = replace(
        context.binding, effective_from=later, effective_to=later
    )
    result = evaluate_price_bar_quality(bar, replace(context, binding=binding))
    assert result.findings[0].code is FindingCode.BINDING_MISMATCH


def test_deterministic_order_and_no_mutation(bar: PriceBar) -> None:
    candidate = replace(bar, **{"volume": Decimal("-1"), "open": Decimal("0")})
    same = replace(bar, **{"open": Decimal("0"), "volume": Decimal("-1")})
    result = evaluate_price_bar_quality(candidate)
    assert result == evaluate_price_bar_quality(same)
    assert tuple(f.code for f in result.findings) == (
        FindingCode.NEGATIVE_VOLUME,
        FindingCode.NONPOSITIVE_PRICE,
        FindingCode.PRICE_OUTSIDE_RANGE,
        FindingCode.BINDING_CONTEXT_MISSING,
        FindingCode.RAW_CONTEXT_MISSING,
    )
    with pytest.raises(FrozenInstanceError):
        setattr(result, "available_at", _INGESTED)
    with pytest.raises(FrozenInstanceError):
        setattr(result.candidate, "open", Decimal("10"))


def test_result_rejects_availability_and_caller_classification(
    bar: PriceBar,
) -> None:
    result = evaluate_price_bar_quality(bar)
    with pytest.raises(ValueError, match="unverified publication"):
        replace(result, classification=QualityClassification.PIT_ELIGIBLE)
    with pytest.raises(ValueError, match="unverified publication"):
        replace(result, available_at=_INGESTED)
    with pytest.raises(ValueError, match="classification differs"):
        replace(result, classification=QualityClassification.INVALID)


def test_unsafe_binding_locator_rejects_result_without_rewriting_candidate(
    bar: PriceBar,
) -> None:
    marker = "https://example.invalid/?token=SYNTHETIC"
    candidate = replace(
        bar, lineage=replace(bar.lineage, binding_evidence_reference=marker)
    )
    with pytest.raises(ValueError, match="^invalid quality binding locator$"):
        evaluate_price_bar_quality(candidate)
    assert candidate.lineage.binding_evidence_reference == marker


def _approved_assignment() -> SecurityMaster:
    evidence = IdentityEvidence(
        "authority", "assertion", "v1", "listing:v1", _DAY, _DAY
    )
    return SecurityMaster(
        "security-17",
        Provider.MASSIVE,
        "AAPL",
        "listing-7",
        evidence,
        "XNAS",
        "CAD",
        _DAY,
        _DAY,
    )


def _projected_binding() -> SecurityBinding:
    record = _approved_assignment()
    result = project_security_binding((record,), "AAPL", _DAY)
    assert result.binding is not None
    return result.binding


def _normalized_capture(
    path: Path, run_id: str = "run-2"
) -> tuple[PriceBar, SqliteRawStore]:
    values = {"o": 10, "h": 11, "l": 10, "c": 11, "v": 0, "t": _STAMP}
    response = json_response({"status": "OK", "results": [values]})
    acquirer = Acquirer(ScriptedTransport([response]), clock=FakeClock())
    validated = validated_request()
    request = replace(
        validated, request=replace(validated.request, run_id=run_id)
    )
    receipt = capture_raw(acquirer.acquire(request), SqliteRawStore(path))
    store = SqliteRawStore(path)
    binding = _projected_binding()
    ids = (receipt.run_id, receipt.request_id)
    normalized = normalize_massive_price_bars(store, *ids, (binding,))
    assert normalized.issues == ()
    (bar,) = normalized.bars
    return bar, store


def test_verified_sqlite_normalization_hands_off_to_quality(
    tmp_path: Path,
) -> None:
    bar, store = _normalized_capture(tmp_path / "raw.sqlite")
    result = evaluate_verified_price_bar_quality(
        bar, store, (_approved_assignment(),)
    )
    assert result.is_evaluator_issued
    assert result.classification is QualityClassification.PIT_UNKNOWN
    assert [item.code for item in result.findings] == [
        FindingCode.IDENTITY_AUTHORITY_UNVERIFIED
    ]
    assert (
        result.provenance
        is PriceBarProvenance.RAW_VERIFIED_IDENTITY_AUTHORITY_UNVERIFIED
    )
    assert result.available_at is None
    assert isinstance(result.candidate, PriceBar)
    lineage = result.candidate.lineage
    assert result.revision.lineage.raw_payload_id == lineage.raw_payload_id
    assert result.revision.lineage.run_id == lineage.run_id
    assert result.revision.lineage.request_id == lineage.request_id
    assert result.evidence_references == (lineage.binding_evidence_reference,)


def test_replacement_cannot_reuse_issued_quality_for_invalid_bar(
    bar: PriceBar,
) -> None:
    clean = evaluate_price_bar_quality(bar)
    invalid = replace(bar, open=Decimal("-1"))
    altered = replace(clean, candidate=invalid)
    assert clean.is_evaluator_issued
    assert not altered.is_evaluator_issued
    evaluated = evaluate_price_bar_quality(invalid)
    assert evaluated.is_evaluator_issued
    assert evaluated.classification is QualityClassification.INVALID
    assert evaluated.candidate is invalid
    assert evaluated.revision.lineage == clean.revision.lineage


def test_replacing_candidate_or_revision_rejects_mismatched_fingerprint(
    bar: PriceBar,
) -> None:
    result = evaluate_price_bar_quality(bar)
    with pytest.raises(
        ValueError, match="candidate and quality revision differ"
    ):
        replace(
            result,
            candidate=replace(bar, source_revision_fingerprint="f" * 64),
        )
    with pytest.raises(
        ValueError, match="candidate and quality revision differ"
    ):
        replace(
            result,
            revision=replace(
                result.revision, source_revision_fingerprint="f" * 64
            ),
        )


@pytest.mark.parametrize("version", [-1, 2, True])
def test_invalid_candidate_schema_is_rejected(
    bar: PriceBar, version: int
) -> None:
    original = evaluate_price_bar_quality(bar)
    candidate = replace(bar)
    object.__setattr__(candidate, "schema_version", version)
    with pytest.raises(
        ValueError, match="unsupported PriceBar schema version"
    ):
        evaluate_price_bar_quality(candidate)
    with pytest.raises(
        ValueError, match="unsupported PriceBar schema version"
    ):
        replace(original, candidate=candidate)


def test_invented_policy_version_is_rejected(bar: PriceBar) -> None:
    result = evaluate_price_bar_quality(bar)
    with pytest.raises(ValueError, match="unsupported quality policy version"):
        replace(result, policy_version="invented-policy")


def test_public_construction_can_describe_but_cannot_issue_decision(
    bar: PriceBar,
) -> None:
    issued = evaluate_price_bar_quality(bar)
    assembled = QualityPitResult(
        bar,
        issued.revision,
        issued.findings,
        issued.classification,
        issued.available_at,
        issued.reasons,
        issued.evidence_references,
        issued.policy_version,
    )
    assert assembled != issued and assembled.candidate is bar
    assert issued.is_evaluator_issued and not assembled.is_evaluator_issued
    assert not replace(issued).is_evaluator_issued


def test_metadata_replacement_requires_reevaluation(bar: PriceBar) -> None:
    issued = evaluate_price_bar_quality(bar)
    revised = replace(issued, evidence_references=())
    assert not revised.is_evaluator_issued
    assert revised.candidate is issued.candidate
    assert revised.evidence_references != issued.evidence_references
    with pytest.raises(
        ValueError, match="unsupported quality result schema version"
    ):
        replace(issued, schema_version=2)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("sha256", "not-a-digest"),
        ("byte_count", -1),
        ("attempt_ordinal", 0),
    ],
)
def test_malformed_metadata_is_unsupported(
    bar: PriceBar,
    context: PriceBarQualityContext,
    field: str,
    value: object,
) -> None:
    assert context.payload is not None
    payload = replace(context.payload, **{field: value})
    result = evaluate_price_bar_quality(bar, replace(context, payload=payload))
    assert result.provenance is PriceBarProvenance.UNVERIFIED
    assert result.classification is QualityClassification.PIT_UNKNOWN
    assert FindingCode.RAW_CONTEXT_UNSUPPORTED in {
        item.code for item in result.findings
    }


def test_matching_synthetic_context_grants_no_provenance(
    bar: PriceBar,
    context: PriceBarQualityContext,
) -> None:
    assert context.binding is not None
    invented = replace(bar, security_id="invented")
    binding = replace(context.binding, security_id=invented.security_id)
    result = evaluate_price_bar_quality(
        invented, replace(context, binding=binding)
    )
    assert result.findings == ()
    assert result.provenance is PriceBarProvenance.UNVERIFIED
    assert result.is_evaluator_issued


def test_production_rejects_out_of_range_row_locator(tmp_path: Path) -> None:
    bar, store = _normalized_capture(tmp_path / "raw.sqlite")
    candidate = replace(
        bar, lineage=replace(bar.lineage, record_index=2_000_000)
    )
    result = evaluate_verified_price_bar_quality(
        candidate, store, (_approved_assignment(),)
    )
    assert result.provenance is PriceBarProvenance.UNVERIFIED
    assert result.classification is QualityClassification.INVALID
    assert result.findings[0].code is FindingCode.RAW_RECORD_MISMATCH


@pytest.mark.parametrize("field", ["open", "raw_payload_id", "source_symbol"])
def test_production_compares_candidate_to_verified_source(
    tmp_path: Path, field: str
) -> None:
    bar, store = _normalized_capture(tmp_path / "raw.sqlite")
    candidate = _candidate_mismatch(bar, field)
    result = evaluate_verified_price_bar_quality(
        candidate, store, (_approved_assignment(),)
    )
    assert result.classification is QualityClassification.INVALID
    assert result.provenance is PriceBarProvenance.UNVERIFIED
    expected = (
        FindingCode.RAW_RECORD_MISMATCH
        if field == "open"
        else FindingCode.RAW_LINEAGE_MISMATCH
    )
    assert result.findings[0].code is expected


def _candidate_mismatch(bar: PriceBar, field: str) -> PriceBar:
    if field == "open":
        return replace(bar, open=Decimal("10.01"))
    if field == "raw_payload_id":
        return replace(
            bar, lineage=replace(bar.lineage, raw_payload_id="e" * 64)
        )
    return replace(bar, source_symbol="OTHER")


def test_conflicting_component_4d_claims_do_not_establish_identity(
    tmp_path: Path,
) -> None:
    bar, store = _normalized_capture(tmp_path / "raw.sqlite")
    established = _approved_assignment()
    competing = replace(
        established, source_identity="other", security_id="other"
    )
    result = evaluate_verified_price_bar_quality(
        bar, store, (established, competing)
    )
    assert result.classification is QualityClassification.INVALID
    assert result.provenance is PriceBarProvenance.RAW_CAPTURE_VERIFIED
    assert result.findings[0].code is FindingCode.IDENTITY_CONFLICT


def test_production_cannot_accept_forged_identity_even_when_ohlcv_matches(
    tmp_path: Path,
) -> None:
    bar, store = _normalized_capture(tmp_path / "raw.sqlite")
    result = evaluate_verified_price_bar_quality(
        replace(bar, security_id="forged"), store, (_approved_assignment(),)
    )
    assert result.classification is QualityClassification.INVALID
    assert result.provenance is PriceBarProvenance.RAW_CAPTURE_VERIFIED
    assert result.findings[0].code is FindingCode.BINDING_MISMATCH


def test_production_provenance_does_not_survive_result_replacement(
    tmp_path: Path,
) -> None:
    bar, store = _normalized_capture(tmp_path / "raw.sqlite")
    result = evaluate_verified_price_bar_quality(
        bar, store, (_approved_assignment(),)
    )
    cloned = replace(result)
    assert cloned.provenance is PriceBarProvenance.UNVERIFIED
    assert not cloned.is_evaluator_issued


def test_verified_quality_rejects_missing_capture(
    bar: PriceBar, tmp_path: Path
) -> None:
    with pytest.raises(RawBatchUnavailableError):
        evaluate_verified_price_bar_quality(
            bar, SqliteRawStore(tmp_path / "empty.sqlite"), ()
        )


def test_verified_quality_rejects_corrupt_capture(tmp_path: Path) -> None:
    path = tmp_path / "raw.sqlite"
    bar, store = _normalized_capture(path)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("DROP TRIGGER raw_payloads_no_update")
        connection.execute(
            "UPDATE raw_payloads SET body = zeroblob(byte_count)"
        )
    with pytest.raises(RawIntegrityError, match="payload integrity"):
        evaluate_verified_price_bar_quality(
            bar, store, (_approved_assignment(),)
        )


def test_verified_quality_rejects_incomplete_capture(
    bar: PriceBar, tmp_path: Path
) -> None:
    failed = json_response({"status": "ERROR"}, status=404)
    acquirer = Acquirer(ScriptedTransport([failed]), clock=FakeClock())
    store = SqliteRawStore(tmp_path / "raw.sqlite")
    receipt = capture_raw(acquirer.acquire(validated_request()), store)
    lineage = replace(
        bar.lineage, run_id=receipt.run_id, request_id=receipt.request_id
    )
    assert not receipt.requested_window_verified
    with pytest.raises(RawBatchUnavailableError):
        evaluate_verified_price_bar_quality(
            replace(bar, lineage=lineage), store, ()
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("raw_payload_id", []),
        ("raw_payload_id", {}),
        ("raw_payload_id", object()),
        ("raw_payload_id", "https://example.invalid/?token=SYNTHETIC"),
        ("raw_payload_id", "d" * 65),
        ("run_id", "x" * 129),
        ("run_id", "run\nSYNTHETIC"),
        ("run_id", "run SYNTHETIC"),
        ("request_id", "request#SYNTHETIC"),
        ("request_id", "request/SYNTHETIC"),
        ("request_id", r"request\SYNTHETIC"),
        ("request_id", "HTTPS:v1"),
        ("record_index", -1),
        ("record_index", True),
        ("record_index", 1.0),
        ("assertion_reference", "id?token=SYNTHETIC"),
    ],
)
def test_locator_rejects_invalid_types_and_syntax_on_construction_and_replace(
    field: str,
    value: object,
) -> None:
    with pytest.raises(ValueError, match="^invalid quality "):
        SourceLineageLocator(**{field: value})
    with pytest.raises(ValueError, match="^invalid quality ") as error:
        replace(SourceLineageLocator(), **{field: value})
    assert "SYNTHETIC" not in str(error.value)


def test_valid_locators_are_preserved_in_safe_serialization(
    bar: PriceBar,
) -> None:
    lineage = replace(
        bar.lineage, run_id="run:2026.01", request_id="request_07-v2"
    )
    result = evaluate_price_bar_quality(replace(bar, lineage=lineage))
    locator = asdict(result)["revision"]["lineage"]
    assert locator["run_id"] == lineage.run_id
    assert locator["request_id"] == lineage.request_id
    assert locator["raw_payload_id"] == _PAYLOAD_ID
    assert locator["record_index"] == 0
    assert asdict(result)["evidence_references"] == (_EVIDENCE_ID,)
    assertion = SourceLineageLocator(assertion_reference=_EVIDENCE_ID)
    assert asdict(assertion)["assertion_reference"] == _EVIDENCE_ID
    assert "SYNTHETIC" not in repr(result)


@pytest.mark.parametrize("verified", [False, True])
def test_unsafe_candidate_payload_locator_cannot_enter_result(
    bar: PriceBar,
    tmp_path: Path,
    verified: bool,
) -> None:
    marker = "https://example.invalid/?token=SYNTHETIC"
    candidate = replace(
        bar, lineage=replace(bar.lineage, raw_payload_id=marker)
    )
    with pytest.raises(
        ValueError, match="^invalid quality raw payload locator$"
    ):
        if verified:
            evaluate_verified_price_bar_quality(
                candidate, SqliteRawStore(tmp_path / "empty.sqlite"), ()
            )
        else:
            evaluate_price_bar_quality(candidate)
    assert candidate.lineage.raw_payload_id == marker


def test_result_replacement_cannot_use_unsafe_canonical_locator(
    bar: PriceBar,
) -> None:
    issued = evaluate_price_bar_quality(bar)
    candidate = replace(
        bar,
        lineage=replace(bar.lineage, raw_payload_id="unsafe?token=SYNTHETIC"),
    )
    with pytest.raises(
        ValueError, match="^invalid quality raw payload locator$"
    ):
        replace(issued, candidate=candidate)


def test_negative_candidate_index_is_rejected_before_verified_lookup(
    bar: PriceBar,
    tmp_path: Path,
) -> None:
    lineage = replace(bar.lineage)
    object.__setattr__(lineage, "record_index", -1)
    candidate = replace(bar, lineage=lineage)
    with pytest.raises(ValueError, match="^invalid quality record index$"):
        evaluate_verified_price_bar_quality(
            candidate, SqliteRawStore(tmp_path / "empty.sqlite"), ()
        )


def test_direct_construction_canonicalizes_reversed_findings(
    bar: PriceBar,
) -> None:
    issued = evaluate_price_bar_quality(bar)
    result = QualityPitResult(
        issued.candidate,
        issued.revision,
        issued.findings[::-1],
        issued.classification,
        issued.available_at,
        issued.reasons,
        issued.evidence_references,
        issued.policy_version,
    )
    assert not result.is_evaluator_issued
    assert result.findings == issued.findings
    assert result.classification is QualityClassification.PIT_UNKNOWN


def test_replacement_canonicalizes_order_and_exact_duplicates(
    bar: PriceBar,
) -> None:
    candidate = replace(bar, open=Decimal("0"))
    issued = evaluate_price_bar_quality(candidate)
    duplicate = replace(issued.findings[0])
    result = replace(issued, findings=(duplicate, *issued.findings[::-1]))
    assert result.findings == issued.findings
    assert not result.is_evaluator_issued
    assert result.candidate is candidate
    assert result.classification is QualityClassification.INVALID
    assert result.reasons == issued.reasons


def test_canonical_order_preserves_distinct_fields_and_locations(
    bar: PriceBar,
) -> None:
    close = QualityFinding(
        FindingCode.PRICE_OUTSIDE_RANGE,
        QualitySeverity.ERROR,
        FindingLocation.CANDIDATE,
        QualityField.CLOSE,
    )
    raw = replace(close, evidence_locator=FindingLocation.RAW_CAPTURE)
    opened = replace(close, field=QualityField.OPEN)
    no_field = replace(close, field=None)
    issued = evaluate_price_bar_quality(replace(bar, open=Decimal("0")))
    result = replace(issued, findings=(opened, raw, no_field, close, raw))
    assert result.findings == (no_field, close, raw, opened)


def test_canonical_order_places_severity_before_code(bar: PriceBar) -> None:
    issued = evaluate_price_bar_quality(replace(bar, volume=Decimal("-1")))
    assert issued.findings[0].severity is QualitySeverity.ERROR
    assert issued.findings[1].code is FindingCode.BINDING_CONTEXT_MISSING


@pytest.mark.parametrize("finding_count", [0, 1])
def test_short_finding_tuples_remain_valid(
    bar: PriceBar, finding_count: int
) -> None:
    issued = evaluate_price_bar_quality(bar)
    findings = issued.findings[:finding_count]
    result = replace(issued, findings=findings)
    assert result.findings == findings
    assert result.classification is QualityClassification.PIT_UNKNOWN


def test_invalid_finding_tuple_error_does_not_echo_values(
    bar: PriceBar,
) -> None:
    issued = evaluate_price_bar_quality(bar)
    with pytest.raises(
        ValueError, match="^quality findings require an immutable typed tuple$"
    ):
        replace(issued, findings=("SYNTHETIC-unsafe",))


@pytest.mark.parametrize(
    "changes",
    [
        {"source_record_key": "v1:" + "e" * 64},
        {"source_revision_fingerprint": "f" * 64},
        {
            "source_record_key": "v1:" + "e" * 64,
            "source_revision_fingerprint": "f" * 64,
        },
    ],
    ids=["key", "fingerprint", "both"],
)
def test_verified_quality_rejects_substituted_source_revision(
    tmp_path: Path,
    changes: dict[str, str],
) -> None:
    original, store = _normalized_capture(tmp_path / "raw.sqlite")
    candidate = replace(original, **changes)
    result = evaluate_verified_price_bar_quality(
        candidate, store, (_approved_assignment(),)
    )
    assert result.is_evaluator_issued and result.candidate is candidate
    assert result.classification is QualityClassification.INVALID
    assert (
        result.provenance
        is PriceBarProvenance.RAW_CAPTURE_VERIFIED_REVISION_UNVERIFIED
    )
    assert result.findings[0].code is FindingCode.SOURCE_REVISION_MISMATCH
    assert (
        result.revision.lineage.raw_payload_id
        == original.lineage.raw_payload_id
    )
    assert result.available_at is None


def test_identical_source_revisions_keep_each_verified_capture_lineage(
    tmp_path: Path,
) -> None:
    path = tmp_path / "raw.sqlite"
    first_bar, _ = _normalized_capture(path)
    second_bar, store = _normalized_capture(path, "repeat-run")
    assertions = (_approved_assignment(),)
    first = evaluate_verified_price_bar_quality(first_bar, store, assertions)
    second = evaluate_verified_price_bar_quality(second_bar, store, assertions)
    expected = PriceBarProvenance.RAW_VERIFIED_IDENTITY_AUTHORITY_UNVERIFIED
    assert first.provenance is second.provenance is expected
    first_ref, second_ref = first.revision, second.revision
    assert first_ref.source_record_key == second_ref.source_record_key
    assert (
        first_ref.source_revision_fingerprint
        == second_ref.source_revision_fingerprint
    )
    first_lineage, second_lineage = first_ref.lineage, second_ref.lineage
    assert first_lineage.raw_payload_id == first_bar.lineage.raw_payload_id
    assert second_lineage.raw_payload_id == second_bar.lineage.raw_payload_id
    assert first_lineage.raw_payload_id != second_lineage.raw_payload_id
    assert first_lineage.run_id != second_lineage.run_id


def test_valid_source_revision_reverifies_identically_after_reopen(
    tmp_path: Path,
) -> None:
    path = tmp_path / "raw.sqlite"
    bar, store = _normalized_capture(path)
    assertions = (_approved_assignment(),)
    result = evaluate_verified_price_bar_quality(bar, store, assertions)
    reopened = evaluate_verified_price_bar_quality(
        bar, SqliteRawStore(path), assertions
    )
    assert reopened == result
    assert reopened.classification is QualityClassification.PIT_UNKNOWN
    assert (
        reopened.provenance
        is PriceBarProvenance.RAW_VERIFIED_IDENTITY_AUTHORITY_UNVERIFIED
    )


def test_unsafe_candidate_source_key_is_rejected_before_issuance(
    tmp_path: Path,
) -> None:
    bar, store = _normalized_capture(tmp_path / "raw.sqlite")
    key = "https://example.invalid/?token=SYNTHETIC"
    candidate = replace(bar, source_record_key=key)
    with pytest.raises(
        ValueError, match="^invalid PriceBar source record key$"
    ):
        evaluate_verified_price_bar_quality(
            candidate, store, (_approved_assignment(),)
        )
    with pytest.raises(
        ValueError, match="^invalid PriceBar source record key$"
    ):
        evaluate_price_bar_quality(candidate)
    assert candidate.source_record_key == key


@pytest.mark.parametrize(
    "key",
    [
        [],
        {},
        42,
        "https:v1",
        "v1:" + "a" * 64 + "?token=SYNTHETIC",
        "v1:" + "a" * 64 + "#SYNTHETIC",
        "v1:" + "a" * 63 + " ",
        "v1:" + "a" * 63 + "\x00",
        "v1:" + "a" * 65,
        "v1:" + "A" * 64,
    ],
)
def test_revision_source_key_validation_on_construction_and_replace(
    bar: PriceBar,
    key: object,
) -> None:
    revision = evaluate_price_bar_quality(bar).revision
    with pytest.raises(
        ValueError, match="^invalid PriceBar source record key$"
    ):
        RecordRevisionRef(
            revision.record_type,
            revision.source_namespace,
            key,
            revision.source_revision_fingerprint,
            revision.schema_version,
            revision.lineage,
        )
    with pytest.raises(
        ValueError, match="^invalid PriceBar source record key$"
    ):
        replace(revision, source_record_key=key)


def test_verified_quality_serializes_legitimate_component_4a_key(
    tmp_path: Path,
) -> None:
    bar, store = _normalized_capture(tmp_path / "raw.sqlite")
    result = evaluate_verified_price_bar_quality(
        bar, store, (_approved_assignment(),)
    )
    serialized = asdict(result)
    assert result.is_evaluator_issued and result.candidate is bar
    assert serialized["revision"]["source_record_key"] == bar.source_record_key
    assert (
        serialized["candidate"]["source_record_key"] == bar.source_record_key
    )
    assert (
        serialized["revision"]["lineage"]["raw_payload_id"]
        == bar.lineage.raw_payload_id
    )
    assert bar.source_record_key not in repr(result)
