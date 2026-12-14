"""Verify dated identity linkage and the existing Massive normalization handoff."""

from dataclasses import FrozenInstanceError, asdict, replace
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from acquisition_helpers import (
    FakeClock,
    ScriptedTransport,
    json_response,
    validated_request,
)

from stock_radar.ingestion.acquisition.workflow import Acquirer
from stock_radar.ingestion.contracts.normalization_results import (
    PriceBarIssueCode,
)
from stock_radar.ingestion.contracts.provider_types import Provider
from stock_radar.ingestion.contracts.raw_capture import RawRunReceipt
from stock_radar.ingestion.contracts.security_master import (
    BindingResolution,
    IssuerResolution,
    SymbolResolution,
    IdentityEvidence,
    IdentityRawLineage,
    IdentityStatus,
    SecurityMaster,
)
from stock_radar.ingestion.normalization.massive_price_bars import (
    normalize_massive_price_bars,
)
from stock_radar.ingestion.normalization.security_master import (
    lookup_issuer_securities,
    project_security_binding,
    resolve_provider_symbol,
)
from stock_radar.ingestion.raw_capture.sqlite_store import SqliteRawStore
from stock_radar.ingestion.raw_capture.workflow import capture_raw

START = date(2026, 1, 1)
END = date(2026, 1, 5)
NEXT = date(2026, 1, 6)
CIK = "0000001234"
MASSIVE = Provider.MASSIVE


def _evidence(
    ref: str,
    first: date = START,
    last: date | None = END,
    *,
    open_ended: bool = False,
) -> IdentityEvidence:
    return IdentityEvidence(
        "test-authority",
        ref,
        "v1",
        ref,
        first,
        last,
        open_ended,
    )


@pytest.fixture
def assignment() -> SecurityMaster:
    return SecurityMaster(
        "security-17",
        MASSIVE,
        "CLASS.A",
        "listing-7",
        _evidence("listing:v1"),
        "XNYS",
        "CAD",
        START,
        END,
    )


def test_contracts_are_immutable_and_pit_is_unset(
    assignment: SecurityMaster,
) -> None:
    with pytest.raises(FrozenInstanceError):
        setattr(assignment, "security_id", "different")
    with pytest.raises(FrozenInstanceError):
        setattr(assignment.evidence, "revision", "v2")
    assert assignment.available_at is None
    assert assignment.security_id == "security-17"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("security_id", ""),
        ("evidence", None),
        ("currency", "cad"),
        ("issuer_cik", CIK),
        ("effective_to", date(2025, 12, 31)),
    ],
)
def test_contract_rejects_invalid_inputs(
    assignment: SecurityMaster,
    field: str,
    value: object,
) -> None:
    with pytest.raises(ValueError):
        replace(assignment, **{field: value})


@pytest.mark.parametrize("cik", ["0000000000", "1234", "００００００１２３４"])
def test_requires_positive_ten_digit_ascii_cik(
    assignment: SecurityMaster, cik: str
) -> None:
    with pytest.raises(ValueError, match="issuer CIK"):
        replace(
            assignment, issuer_cik=cik, issuer_evidence=_evidence("issuer:v1")
        )
    assert lookup_issuer_securities((assignment,), cik, START).status is (
        IdentityStatus.INVALID_IDENTITY_EVIDENCE
    )


def test_evidence_preserves_optional_raw_lineage() -> None:
    lineage = IdentityRawLineage(
        "run",
        "request",
        "payload",
        datetime(2026, 1, 5, tzinfo=timezone.utc),
        "row:0",
    )
    evidence = _evidence("listing:v1")
    with pytest.raises(ValueError, match="requires a provider"):
        replace(evidence, raw_lineage=lineage)
    captured = replace(evidence, provider=MASSIVE, raw_lineage=lineage)
    assert captured.raw_lineage == lineage
    with pytest.raises(
        ValueError, match="invalid identity evidence reference"
    ):
        replace(captured, evidence_reference="")


@pytest.mark.parametrize("when", [START, END])
def test_projection_preserves_symbol_punctuation_and_evidence(
    assignment: SecurityMaster,
    when: date,
) -> None:
    projected = project_security_binding((assignment,), "CLASS.A", when)
    assert projected.status is IdentityStatus.RESOLVED
    assert projected.binding is not None
    assert projected.binding.source_symbol == "CLASS.A"
    assert projected.binding.security_id == assignment.security_id
    assert projected.binding.currency == "CAD"
    assert (
        projected.binding.evidence_reference
        == assignment.evidence.qualified_id(assignment.source_namespace)
    )
    assert projected.evidence_references == ("listing:v1",)


@pytest.fixture
def changed_ticker(assignment: SecurityMaster) -> SecurityMaster:
    return replace(
        assignment,
        source_symbol="CLASS-A",
        evidence=_evidence("renamed:v1", NEXT, NEXT),
        effective_from=NEXT,
        effective_to=NEXT,
    )


def test_ticker_changes_keep_identity(
    assignment: SecurityMaster,
    changed_ticker: SecurityMaster,
) -> None:
    records = (assignment, changed_ticker)
    assert (
        resolve_provider_symbol(records, MASSIVE, "CLASS.A", END).assignment
        == assignment
    )
    assert (
        resolve_provider_symbol(records, MASSIVE, "CLASS-A", NEXT).assignment
        == changed_ticker
    )
    assert (
        resolve_provider_symbol(records, MASSIVE, "CLASS-A", END).status
        is IdentityStatus.MISSING_BINDING
    )


def test_reused_ticker_resolves_to_distinct_id(
    assignment: SecurityMaster,
    changed_ticker: SecurityMaster,
) -> None:
    reused = replace(
        changed_ticker,
        source_symbol="CLASS.A",
        security_id="security-99",
        source_identity="other-listing",
        evidence=_evidence("reuse:v1", NEXT, NEXT),
    )
    records = (reused, assignment)
    assert (
        resolve_provider_symbol(records, MASSIVE, "CLASS.A", END).assignment
        == assignment
    )
    assert (
        resolve_provider_symbol(records, MASSIVE, "CLASS.A", NEXT).assignment
        == reused
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [("security_id", "other"), ("currency", "USD"), ("exchange", "XNAS")],
)
def test_overlapping_conflicts_preserve_competing_references(
    assignment: SecurityMaster,
    field: str,
    value: str,
) -> None:
    competing = replace(
        assignment, evidence=_evidence("alternate:v2"), **{field: value}
    )
    records = (assignment, competing)
    result = project_security_binding(records, "CLASS.A", END)
    assert result.status is IdentityStatus.CONFLICTING_EVIDENCE
    assert result.binding is None
    assert result.evidence_references == ("alternate:v2", "listing:v1")
    assert result == project_security_binding(records[::-1], "CLASS.A", END)


def test_equivalent_distinct_claims_remain_ambiguous(
    assignment: SecurityMaster,
) -> None:
    other = replace(assignment, evidence=_evidence("alternate:v2"))
    records = (assignment, other)
    result = project_security_binding(records, "CLASS.A", START)
    assert result.status is IdentityStatus.AMBIGUOUS_BINDING
    assert result.binding is None
    assert result.evidence_references == ("alternate:v2", "listing:v1")
    assert result == project_security_binding(records[::-1], "CLASS.A", START)
    assert (
        project_security_binding(
            (assignment, assignment), "CLASS.A", START
        ).status
        is IdentityStatus.RESOLVED
    )


@pytest.mark.parametrize("field", ["effective_from", "effective_to"])
def test_unsupported_dates_do_not_resolve(
    assignment: SecurityMaster, field: str
) -> None:
    unresolved = replace(assignment, **{field: None})
    result = project_security_binding((unresolved,), "CLASS.A", START)
    assert result.status is IdentityStatus.INSUFFICIENT_EFFECTIVE_DATE
    assert result.binding is None


def test_open_interval_requires_explicit_authorization(
    assignment: SecurityMaster,
) -> None:
    unapproved = replace(
        assignment, effective_to=None, evidence=_evidence("open:v1", last=None)
    )
    approved = replace(
        unapproved, evidence=replace(unapproved.evidence, open_ended=True)
    )
    assert (
        project_security_binding((unapproved,), "CLASS.A", NEXT).status
        is IdentityStatus.INSUFFICIENT_EFFECTIVE_DATE
    )
    result = project_security_binding((approved,), "CLASS.A", NEXT)
    assert result.binding is not None and result.binding.effective_to is None


def test_evidence_must_cover_entire_assignment(
    assignment: SecurityMaster,
) -> None:
    unmatched = replace(assignment, evidence=_evidence("short:v1", last=START))
    result = project_security_binding((unmatched,), "CLASS.A", START)
    assert result.status is IdentityStatus.INVALID_IDENTITY_EVIDENCE
    assert result.evidence_references == ("short:v1",)


@pytest.mark.parametrize("field", ["currency", "exchange"])
def test_projection_requires_evidenced_metadata(
    assignment: SecurityMaster, field: str
) -> None:
    incomplete = replace(assignment, **{field: None})
    result = project_security_binding((incomplete,), "CLASS.A", START)
    assert result.status is IdentityStatus.MISSING_REQUIRED_METADATA
    assert result.binding is None


@pytest.fixture
def linked(assignment: SecurityMaster) -> SecurityMaster:
    return replace(
        assignment, issuer_cik=CIK, issuer_evidence=_evidence("issuer-a:v1")
    )


def test_issuer_lookup_returns_multiple_listed_securities(
    linked: SecurityMaster,
) -> None:
    other = replace(
        linked,
        security_id="security-02",
        source_symbol="CLASS.B",
        source_identity="listing-8",
        evidence=_evidence("listing-b:v1"),
        issuer_evidence=_evidence("issuer-b:v1"),
    )
    records = (linked, other)
    result = lookup_issuer_securities(records, CIK, END)
    assert result.status is IdentityStatus.RESOLVED
    assert result.security_ids == ("security-02", "security-17")
    assert result.evidence_references == (
        "issuer-a:v1",
        "issuer-b:v1",
        "listing-b:v1",
        "listing:v1",
    )
    assert result == lookup_issuer_securities(records[::-1], CIK, END)


def test_issuer_lookup_is_empty_outside_evidenced_dates(
    linked: SecurityMaster,
) -> None:
    result = lookup_issuer_securities((linked,), CIK, NEXT)
    assert result.status is IdentityStatus.MISSING_BINDING
    assert result.security_ids == ()


def test_conflicting_ciks_on_same_security_are_not_guessed(
    linked: SecurityMaster,
) -> None:
    other = replace(
        linked,
        source_symbol="ALIAS",
        issuer_cik="0000004567",
        issuer_evidence=_evidence("competing-issuer:v1"),
    )
    result = lookup_issuer_securities((linked, other), CIK, START)
    assert result.status is IdentityStatus.CONFLICTING_EVIDENCE
    assert result.security_ids == ()
    assert result.evidence_references == (
        "competing-issuer:v1",
        "issuer-a:v1",
        "listing:v1",
    )


def test_issuer_lookup_retains_equivalent_support(
    linked: SecurityMaster,
) -> None:
    corroborated = replace(
        linked, issuer_evidence=_evidence("independent-issuer:v1")
    )
    result = lookup_issuer_securities((corroborated, linked), CIK, START)
    assert result.security_ids == (linked.security_id,)
    assert result.evidence_references == (
        "independent-issuer:v1",
        "issuer-a:v1",
        "listing:v1",
    )


MASSIVE_BARS = {
    "status": "OK",
    "results": [{"t": 1767312000000, "o": 1, "h": 2, "l": 1, "c": 2, "v": 10}],
}


@pytest.fixture
def committed_bars(tmp_path: Path) -> tuple[SqliteRawStore, RawRunReceipt]:
    transport = ScriptedTransport([json_response(MASSIVE_BARS)])
    acquisition = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request()
    )
    store = SqliteRawStore(tmp_path / "raw.sqlite")
    return store, capture_raw(acquisition, store)


def test_projected_binding_reaches_production_price_bar(
    assignment: SecurityMaster,
    committed_bars: tuple[SqliteRawStore, RawRunReceipt],
) -> None:
    projected = project_security_binding(
        (replace(assignment, source_symbol="AAPL"),), "AAPL", START
    )
    assert projected.binding is not None
    store, receipt = committed_bars
    result = normalize_massive_price_bars(
        store,
        receipt.run_id,
        receipt.request_id,
        (projected.binding,),
    )
    assert result.issues == ()
    (bar,) = result.bars
    assert bar.security_id == assignment.security_id and bar.currency == "CAD"
    assert (
        bar.lineage.binding_evidence_reference
        == assignment.evidence.qualified_id(assignment.source_namespace)
    )
    assert bar.lineage.raw_payload_id == receipt.raw_payload_ids[0]
    assert bar.available_at is None


@pytest.mark.parametrize(
    "changes",
    [
        {"security_id": "different"},
        {"source_symbol": "OTHER"},
        {"source_symbol": "OTHER", "security_id": "different"},
    ],
)
def test_overlapping_source_claims_conflict_across_symbols(
    assignment: SecurityMaster,
    changes: dict[str, str],
) -> None:
    evidence = replace(assignment.evidence, evidence_reference="competing:v1")
    other = replace(assignment, evidence=evidence, **changes)
    records = (assignment, other)
    for symbol in (assignment.source_symbol, other.source_symbol):
        result = resolve_provider_symbol(records, MASSIVE, symbol, END)
        assert result.status is IdentityStatus.CONFLICTING_EVIDENCE
        assert result.assignment is None
        assert result.evidence_references == ("competing:v1", "listing:v1")
        assert result == resolve_provider_symbol(
            records[::-1], MASSIVE, symbol, END
        )


def test_later_cross_symbol_conflict_limits_projection(
    assignment: SecurityMaster,
) -> None:
    other = replace(assignment, source_symbol="OTHER", effective_from=END)
    result = project_security_binding((assignment, other), "CLASS.A", START)
    assert result.binding is not None
    assert result.binding.applies_to("CLASS.A", date(2026, 1, 4))
    assert not result.binding.applies_to("CLASS.A", END)
    conflict = project_security_binding((assignment, other), "CLASS.A", END)
    assert conflict.status is IdentityStatus.CONFLICTING_EVIDENCE
    assert conflict.binding is None


def test_issuer_lookup_rejects_conflicting_source_claim(
    linked: SecurityMaster,
) -> None:
    other = replace(
        linked,
        source_symbol="OTHER",
        security_id="different",
        issuer_cik=None,
        issuer_evidence=None,
    )
    result = lookup_issuer_securities((linked, other), CIK, START)
    assert result.status is IdentityStatus.CONFLICTING_EVIDENCE
    assert result.security_ids == ()
    assert result.evidence_references == ("issuer-a:v1", "listing:v1")


def test_cross_symbol_conflict_rejects_unsafe_reference_before_projection(
    assignment: SecurityMaster,
) -> None:
    with pytest.raises(
        ValueError, match="^invalid identity evidence reference$"
    ):
        evidence = replace(
            assignment.evidence,
            evidence_reference="https://example.invalid/item?token=SYNTHETIC",
        )
        other = replace(assignment, source_symbol="OTHER", evidence=evidence)
        project_security_binding((assignment, other), "CLASS.A", START)


@pytest.mark.parametrize("aapl_id", ["security-17", "different"])
def test_conflicting_identity_cannot_label_committed_price(
    assignment: SecurityMaster,
    committed_bars: tuple[SqliteRawStore, RawRunReceipt],
    aapl_id: str,
) -> None:
    aapl = replace(assignment, source_symbol="AAPL", security_id=aapl_id)
    other_id = (
        "different"
        if aapl_id == assignment.security_id
        else assignment.security_id
    )
    other = replace(assignment, source_symbol="OTHER", security_id=other_id)
    projection = project_security_binding((aapl, other), "AAPL", START)
    assert projection.status is IdentityStatus.CONFLICTING_EVIDENCE
    assert projection.binding is None
    store, receipt = committed_bars
    result = normalize_massive_price_bars(
        store, receipt.run_id, receipt.request_id, ()
    )
    assert result.bars == ()
    assert result.issues[0].code is PriceBarIssueCode.MISSING_SECURITY_BINDING


def test_gap_between_disjoint_source_claims_stays_unresolved(
    assignment: SecurityMaster,
) -> None:
    later = replace(
        assignment,
        effective_from=NEXT,
        effective_to=NEXT,
        evidence=_evidence("later:v2", NEXT, NEXT),
    )
    early = replace(assignment, effective_to=START)
    result = project_security_binding((later, early), "CLASS.A", END)
    assert result.status is IdentityStatus.MISSING_BINDING
    assert result.binding is None


@pytest.fixture
def disputed_alias(linked: SecurityMaster) -> SecurityMaster:
    return replace(
        linked,
        source_symbol="ALIAS",
        source_identity="alias-listing",
        evidence=_evidence("alias:v1"),
        issuer_cik="0000004567",
        issuer_evidence=_evidence("competing-issuer:v1"),
    )


@pytest.mark.parametrize("symbol", ["CLASS.A", "ALIAS"])
def test_overlapping_alias_ciks_block_symbol_and_projection(
    linked: SecurityMaster,
    disputed_alias: SecurityMaster,
    symbol: str,
) -> None:
    records = (linked, disputed_alias)
    resolution = resolve_provider_symbol(records, MASSIVE, symbol, END)
    projection = project_security_binding(records, symbol, END)
    assert (
        resolution.status
        is projection.status
        is IdentityStatus.CONFLICTING_EVIDENCE
    )
    assert resolution.assignment is None and projection.binding is None
    assert resolution.evidence_references == projection.evidence_references
    assert resolution.evidence_references == (
        "alias:v1",
        "competing-issuer:v1",
        "issuer-a:v1",
        "listing:v1",
    )
    assert resolution == resolve_provider_symbol(
        records[::-1], MASSIVE, symbol, END
    )
    assert projection == project_security_binding(records[::-1], symbol, END)


@pytest.mark.parametrize("same_issuer", [True, False])
def test_disjoint_ticker_assignments_can_keep_or_change_issuer(
    linked: SecurityMaster,
    disputed_alias: SecurityMaster,
    same_issuer: bool,
) -> None:
    later_cik = CIK if same_issuer else disputed_alias.issuer_cik
    later = replace(
        disputed_alias,
        effective_from=NEXT,
        effective_to=NEXT,
        evidence=_evidence("later-listing:v1", NEXT, NEXT),
        issuer_cik=later_cik,
        issuer_evidence=_evidence("later-issuer:v1", NEXT, NEXT),
    )
    records = (later, linked)
    assert (
        resolve_provider_symbol(records, MASSIVE, "CLASS.A", END).assignment
        == linked
    )
    assert (
        resolve_provider_symbol(records, MASSIVE, "ALIAS", NEXT).assignment
        == later
    )


def test_unlinked_alias_does_not_contradict_known_cik(
    linked: SecurityMaster,
) -> None:
    unlinked = replace(
        linked,
        source_symbol="ALIAS",
        source_identity="alias-listing",
        issuer_cik=None,
        issuer_evidence=None,
    )
    records = (linked, unlinked)
    assert (
        resolve_provider_symbol(records, MASSIVE, "ALIAS", START).assignment
        == unlinked
    )
    assert (
        project_security_binding(records, "CLASS.A", START).binding is not None
    )
    assert lookup_issuer_securities(records, CIK, START).security_ids == (
        linked.security_id,
    )


def test_unlinked_projection_stops_at_later_alias_conflict(
    linked: SecurityMaster,
    disputed_alias: SecurityMaster,
) -> None:
    unlinked = replace(
        linked,
        source_symbol="UNLINKED",
        source_identity="unlinked",
        issuer_cik=None,
        issuer_evidence=None,
    )
    later = replace(disputed_alias, effective_from=END)
    records = (unlinked, linked, later)
    safe = project_security_binding(records, "UNLINKED", START)
    assert safe.binding is not None
    assert safe.binding.effective_to == date(2026, 1, 4)
    assert (
        project_security_binding(records, "UNLINKED", END).status
        is IdentityStatus.CONFLICTING_EVIDENCE
    )


def test_disputed_issuer_cannot_label_committed_price(
    linked: SecurityMaster,
    disputed_alias: SecurityMaster,
    committed_bars: tuple[SqliteRawStore, RawRunReceipt],
) -> None:
    aapl = replace(linked, source_symbol="AAPL")
    projected = project_security_binding((aapl, disputed_alias), "AAPL", START)
    assert projected.status is IdentityStatus.CONFLICTING_EVIDENCE
    assert projected.binding is None
    store, receipt = committed_bars
    result = normalize_massive_price_bars(
        store, receipt.run_id, receipt.request_id, ()
    )
    assert result.bars == ()
    assert result.issues[0].code is PriceBarIssueCode.MISSING_SECURITY_BINDING


@pytest.mark.parametrize(
    "reference",
    [
        "listing:v1",
        "assertion_7.2",
        "a" * 128,
        "row:0",
        "source-identity",
        "evidence_42",
        "assertion.v2",
    ],
)
def test_qualified_identifier_is_preserved_in_serialized_binding(
    assignment: SecurityMaster,
    reference: str,
) -> None:
    evidence = replace(assignment.evidence, evidence_reference=reference)
    record = replace(assignment, evidence=evidence)
    projected = project_security_binding((record,), "CLASS.A", START)
    assert projected.binding is not None
    assert asdict(projected.binding)[
        "evidence_reference"
    ] == evidence.qualified_id(record.source_namespace)
    assert projected.evidence_ids == (
        evidence.qualified_id(record.source_namespace),
    )
    assert projected.evidence_references == (reference,)


@pytest.mark.parametrize(
    "reference",
    [
        "https://example.invalid",
        "https://example.invalid/item?apiKey=SYNTHETIC",
        "id?access_token=SYNTHETIC",
        "id?password=SYNTHETIC",
        "id?authorization=SYNTHETIC",
        "id#SYNTHETIC",
        "id/SYNTHETIC",
        r"id\SYNTHETIC",
        "id\x00SYNTHETIC",
        "id\nSYNTHETIC",
        "id SYNTHETIC",
        "Authorization:Bearer SYNTHETIC",
        "apiKey=SYNTHETIC",
        "id%3FSYNTHETIC",
        "a" * 129,
        "tel:1234",
        "https:v1",
        "HTTP:v2",
        "ftp:v1",
        "file:1",
        "mailto:v1",
        "data:1",
        "JavaScript:v1",
    ],
)
def test_unsafe_reference_rejected_by_construction_and_replace(
    assignment: SecurityMaster,
    reference: str,
) -> None:
    with pytest.raises(ValueError) as constructed:
        IdentityEvidence("authority", "assertion", "v1", reference)
    with pytest.raises(ValueError) as replaced:
        replace(assignment.evidence, evidence_reference=reference)
    assert (
        str(constructed.value)
        == str(replaced.value)
        == "invalid identity evidence reference"
    )


@pytest.mark.parametrize(
    "result_type", [SymbolResolution, BindingResolution, IssuerResolution]
)
def test_resolution_contracts_reject_unsafe_references(
    result_type: type[SymbolResolution | BindingResolution | IssuerResolution],
) -> None:
    with pytest.raises(
        ValueError, match="^invalid identity evidence reference$"
    ):
        result_type(
            IdentityStatus.CONFLICTING_EVIDENCE,
            evidence_references=("id?token=SYNTHETIC",),
        )


def test_binding_resolution_rejects_unsanitized_nested_reference(
    assignment: SecurityMaster,
) -> None:
    result = project_security_binding((assignment,), "CLASS.A", START)
    assert result.binding is not None
    unsafe = replace(result.binding, evidence_reference="id#SYNTHETIC")
    with pytest.raises(
        ValueError, match="^invalid identity evidence reference$"
    ):
        replace(result, binding=unsafe)


def test_raw_record_locator_rejects_unsafe_reference() -> None:
    with pytest.raises(
        ValueError, match="^invalid identity evidence reference$"
    ):
        IdentityRawLineage(
            "run",
            "request",
            "payload",
            datetime(2026, 1, 5, tzinfo=timezone.utc),
            "id?token=SYNTHETIC",
        )


@pytest.mark.parametrize(
    ("field", "value"), [("revision", "v2"), ("authority", "other-authority")]
)
def test_shared_reference_keeps_competing_qualified_identifiers(
    assignment: SecurityMaster,
    field: str,
    value: str,
) -> None:
    other = replace(
        assignment, evidence=replace(assignment.evidence, **{field: value})
    )
    records = (assignment, other)
    projected = project_security_binding(records, "CLASS.A", START)
    assert projected.status is IdentityStatus.AMBIGUOUS_BINDING
    assert projected.binding is None
    assert projected.evidence_references == ("listing:v1",)
    assert projected.evidence_ids == tuple(
        sorted(
            (
                assignment.evidence.qualified_id(assignment.source_namespace),
                other.evidence.qualified_id(other.source_namespace),
            )
        )
    )
    assert len(set(projected.evidence_ids)) == 2
    assert projected == project_security_binding(
        records[::-1], "CLASS.A", START
    )


def test_repeated_assertion_resolves_with_one_qualified_identifier(
    assignment: SecurityMaster,
) -> None:
    result = project_security_binding(
        (assignment, replace(assignment)), "CLASS.A", START
    )
    assert result.status is IdentityStatus.RESOLVED
    assert result.evidence_ids == (
        assignment.evidence.qualified_id(assignment.source_namespace),
    )
    assert result.binding is not None
    assert result.binding.evidence_reference == result.evidence_ids[0]


def test_issuer_conflict_preserves_revisions_sharing_reference(
    linked: SecurityMaster,
    disputed_alias: SecurityMaster,
) -> None:
    base = linked.issuer_evidence
    assert base is not None
    revised = replace(base, revision="v2")
    other = replace(disputed_alias, issuer_evidence=revised)
    records = (linked, other)
    result = lookup_issuer_securities(records, CIK, START)
    assert result.status is IdentityStatus.CONFLICTING_EVIDENCE
    assert set(result.evidence_ids) == {
        base.qualified_id(linked.source_namespace),
        revised.qualified_id(other.source_namespace),
        linked.evidence.qualified_id(linked.source_namespace),
        other.evidence.qualified_id(other.source_namespace),
    }
    assert len(result.evidence_ids) == 4
    assert result == lookup_issuer_securities(records[::-1], CIK, START)


def test_source_namespace_qualified_identifier_fixed_vector(
    assignment: SecurityMaster,
) -> None:
    identifier = assignment.evidence.qualified_id(assignment.source_namespace)
    assert identifier == (
        "evidence-v2."
        "2d41e81f3b142195bdcaef03a346b217d35fcd13e3d4957e2f2dac9f6f4fe78b"
    )
    assert identifier != assignment.evidence.qualified_id(
        ("sec_edgar", "listing-7")
    )


def test_reused_assertion_version_is_distinct_across_sources(
    assignment: SecurityMaster,
) -> None:
    other = replace(
        assignment,
        source_identity="listing-8",
        source_symbol="OTHER",
        security_id="another-security",
    )
    records = (assignment, other)
    first = project_security_binding(records, "CLASS.A", START)
    second = project_security_binding(records, "OTHER", START)
    assert first.status is second.status is IdentityStatus.RESOLVED
    assert (
        first.evidence_references
        == second.evidence_references
        == ("listing:v1",)
    )
    assert first.evidence_ids != second.evidence_ids


def test_cross_source_symbol_conflict_keeps_both_identifiers(
    linked: SecurityMaster,
) -> None:
    other = replace(
        linked, source_identity="listing-8", security_id="another-security"
    )
    records = (linked, other)
    result = resolve_provider_symbol(records, MASSIVE, "CLASS.A", END)
    assert result.status is IdentityStatus.CONFLICTING_EVIDENCE
    assert result.assignment is None
    assert len(result.evidence_ids) == 4
    assert result == resolve_provider_symbol(
        records[::-1], MASSIVE, "CLASS.A", END
    )
    issuer = lookup_issuer_securities(records, CIK, END)
    assert (
        issuer.status is result.status
        and issuer.evidence_ids == result.evidence_ids
    )


def test_later_cross_source_conflict_bounds_binding(
    assignment: SecurityMaster,
) -> None:
    later = replace(
        assignment,
        source_identity="listing-8",
        security_id="another-security",
        effective_from=END,
    )
    records = (assignment, later)
    result = project_security_binding(records, "CLASS.A", START)
    assert result.binding is not None
    assert result.binding.effective_to == date(2026, 1, 4)
    conflict = project_security_binding(records, "CLASS.A", END)
    assert conflict.status is IdentityStatus.CONFLICTING_EVIDENCE
    assert conflict.binding is None


def test_unknown_start_cross_source_claim_bounds_later_binding(
    assignment: SecurityMaster,
) -> None:
    unknown = replace(
        assignment,
        source_identity="listing-8",
        security_id="another-security",
        effective_from=None,
        effective_to=date(2026, 1, 2),
    )
    records = (assignment, unknown)
    assert project_security_binding(records, "CLASS.A", START).binding is None
    result = project_security_binding(records, "CLASS.A", END)
    assert result.binding is not None
    assert result.binding.effective_from == date(2026, 1, 3)


def test_cross_source_conflict_cannot_label_same_committed_price(
    assignment: SecurityMaster,
    committed_bars: tuple[SqliteRawStore, RawRunReceipt],
) -> None:
    first = replace(assignment, source_symbol="AAPL")
    other = replace(
        first, source_identity="listing-8", security_id="another-security"
    )
    records = (first, other)
    store, receipt = committed_bars
    for ordered in (records, records[::-1]):
        result = project_security_binding(ordered, "AAPL", START)
        assert result.status is IdentityStatus.CONFLICTING_EVIDENCE
        assert result.binding is None
        bars = normalize_massive_price_bars(
            store, receipt.run_id, receipt.request_id, ()
        )
        assert bars.bars == ()
        assert (
            bars.issues[0].code is PriceBarIssueCode.MISSING_SECURITY_BINDING
        )
