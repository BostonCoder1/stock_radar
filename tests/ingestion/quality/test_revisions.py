"""Test SecurityMaster revision identity independently of binding resolution."""

from dataclasses import FrozenInstanceError, asdict, replace
from datetime import date, datetime, timedelta, timezone, tzinfo

import pytest

from stock_radar.ingestion.contracts.provider_types import Provider
from stock_radar.ingestion.contracts.security_master import (
    IdentityEvidence,
    IdentityRawLineage,
    IdentityStatus,
    SecurityMaster,
)
from stock_radar.ingestion.normalization.security_master import (
    project_security_binding,
)
from stock_radar.ingestion.quality.revisions import (
    SecurityRevisionGroup,
    group_security_revisions,
    security_assignment_key,
    security_content_fingerprint,
)

_START = date(2026, 1, 1)
_END = date(2026, 1, 5)
_FORGED_EVIDENCE_ID = "https://example.invalid/?token=synthetic"


class ForgedIdentityEvidence(IdentityEvidence):
    def qualified_id(self, namespace: tuple[str, str]) -> str:
        return _FORGED_EVIDENCE_ID


@pytest.fixture
def record() -> SecurityMaster:
    evidence = IdentityEvidence(
        "test-authority", "listing:v1", "v1", "listing:v1", _START, _END
    )
    return SecurityMaster(
        "security-17",
        Provider.MASSIVE,
        "CLASS.A",
        "listing-7",
        evidence,
        "XNYS",
        "CAD",
        _START,
        _END,
    )


def _captured(record: SecurityMaster, run_id: str, day: int) -> SecurityMaster:
    raw = IdentityRawLineage(
        run_id,
        "request",
        "a" * 64,
        datetime(2026, 1, day, tzinfo=timezone.utc),
        "row:0",
    )
    return replace(
        record,
        evidence=replace(
            record.evidence, provider=Provider.MASSIVE, raw_lineage=raw
        ),
    )


def test_fixed_identity_vectors(record: SecurityMaster) -> None:
    assert security_assignment_key(record) == (
        "v1:4ab99c78b0b7e62ed35fb2e555b01733d00913d5fed40457f0f95a0bc1cc1c62"
    )
    assert security_content_fingerprint(record) == (
        "v1:c4920bd1fbfe90a865775b4ff087dc8f7257976240a10ee0e1a15d0e6cde0acf"
    )
    (group,) = group_security_revisions((record, replace(record)))
    assert group.observations == (record,)
    assert group.issuer_evidence_id is None
    assert group.observations[0].evidence.raw_lineage is None


@pytest.mark.parametrize("observations", [[], {}, (), ("wrong",)])
def test_group_constructor_rejects_invalid_observations(
    record: SecurityMaster, observations: object
) -> None:
    (group,) = group_security_revisions((record,))
    with pytest.raises(ValueError, match="security revision"):
        SecurityRevisionGroup(
            group.assignment_key,
            group.content_fingerprint,
            group.listing_evidence_id,
            group.issuer_evidence_id,
            observations,
        )


@pytest.mark.parametrize(
    "field",
    [
        "assignment_key",
        "content_fingerprint",
        "listing_evidence_id",
        "issuer_evidence_id",
    ],
)
@pytest.mark.parametrize(
    "value", ["v1:" + "0" * 64, "https://example.invalid/?token=synthetic"]
)
def test_group_rejects_fabricated_identity(
    record: SecurityMaster, field: str, value: str
) -> None:
    (group,) = group_security_revisions((record,))
    arguments = {
        "assignment_key": group.assignment_key,
        "content_fingerprint": group.content_fingerprint,
        "listing_evidence_id": group.listing_evidence_id,
        "issuer_evidence_id": group.issuer_evidence_id,
        "observations": group.observations,
        field: value,
    }
    with pytest.raises(ValueError) as direct:
        SecurityRevisionGroup(**arguments)
    with pytest.raises(ValueError) as replaced:
        replace(group, **{field: value})
    assert (
        str(direct.value)
        == str(replaced.value)
        == ("security revision group identity mismatch")
    )
    assert value not in repr(group)
    assert value not in repr(asdict(group))


def test_group_constructor_canonicalizes_valid_members(
    record: SecurityMaster,
) -> None:
    first = _captured(record, "run-a", 5)
    second = _captured(record, "run-b", 5)
    (expected,) = group_security_revisions((first, second))
    direct = SecurityRevisionGroup(
        expected.assignment_key,
        expected.content_fingerprint,
        expected.listing_evidence_id,
        expected.issuer_evidence_id,
        (second, first, second),
    )
    assert direct == expected
    assert direct.observations[0] is first
    assert direct.observations[1] is second


def test_group_rejects_members_from_a_different_revision(
    record: SecurityMaster,
) -> None:
    (group,) = group_security_revisions((record,))
    other = replace(record, evidence=replace(record.evidence, revision="v2"))
    with pytest.raises(ValueError, match="security revision group identity"):
        replace(group, observations=(record, other))
    assert len(group_security_revisions((record, other))) == 2


@pytest.mark.parametrize("role", ["evidence", "issuer_evidence"])
def test_group_rejects_overridden_evidence_derivation(
    record: SecurityMaster, role: str
) -> None:
    linked = replace(
        record, issuer_cik="0000001234", issuer_evidence=record.evidence
    )
    forged = ForgedIdentityEvidence(**asdict(record.evidence))
    candidate = replace(linked, **{role: forged})
    (group,) = group_security_revisions((linked,))
    assert group.issuer_evidence_id == group.listing_evidence_id
    with pytest.raises(ValueError) as grouped:
        group_security_revisions((candidate,))
    with pytest.raises(ValueError) as direct:
        _construct_with_evidence(group, candidate, role)
    with pytest.raises(ValueError) as replaced:
        replace(group, observations=(candidate,))
    assert {str(error.value) for error in (grouped, direct, replaced)} == {
        "invalid security revision evidence"
    }
    assert _FORGED_EVIDENCE_ID not in repr(group)
    assert _FORGED_EVIDENCE_ID not in repr(asdict(group))


def _construct_with_evidence(
    group: SecurityRevisionGroup, candidate: SecurityMaster, role: str
) -> SecurityRevisionGroup:
    return SecurityRevisionGroup(
        group.assignment_key,
        group.content_fingerprint,
        (
            _FORGED_EVIDENCE_ID
            if role == "evidence"
            else group.listing_evidence_id
        ),
        (
            _FORGED_EVIDENCE_ID
            if role == "issuer_evidence"
            else group.issuer_evidence_id
        ),
        (candidate,),
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("security_id", "security-18"),
        ("exchange", "XNAS"),
        ("currency", "USD"),
    ],
)
def test_changed_claim_retains_distinct_content(
    record: SecurityMaster, field: str, value: str
) -> None:
    changed = replace(record, **{field: value})
    groups = group_security_revisions((record, changed))
    assert len(groups) == 2
    assert groups[0].assignment_key == groups[1].assignment_key
    assert groups[0].content_fingerprint != groups[1].content_fingerprint
    assert {g.observations[0] for g in groups} == {record, changed}


def test_effective_start_changes_assignment_key(
    record: SecurityMaster,
) -> None:
    later = replace(record, effective_from=date(2026, 1, 2))
    unknown = replace(record, effective_from=None)
    groups = group_security_revisions((record, later, unknown))
    assert len({g.assignment_key for g in groups}) == 3
    assert len({g.listing_evidence_id for g in groups}) == 1


def test_issuer_and_support_enter_content_fingerprint(
    record: SecurityMaster,
) -> None:
    linked = replace(
        record, issuer_cik="0000001234", issuer_evidence=record.evidence
    )
    other = replace(linked, issuer_cik="0000001235")
    support = replace(record.evidence, effective_from=date(2025, 12, 31))
    changed = replace(record, evidence=support)
    groups = group_security_revisions((record, linked, other, changed))
    assert len({g.content_fingerprint for g in groups}) == 4
    assert len({g.assignment_key for g in groups}) == 1
    (group,) = group_security_revisions((linked,))
    assert group.listing_evidence_id == group.issuer_evidence_id
    assert group.observations[0] is linked
    assert linked.issuer_evidence is record.evidence


def test_revisions_and_repeated_captures_are_preserved(
    record: SecurityMaster,
) -> None:
    first = _captured(record, "run-a", 5)
    later = _captured(record, "run-a", 6)
    other = _captured(record, "run-b", 5)
    revised = replace(first, evidence=replace(first.evidence, revision="v2"))
    inputs = (first, later, other, revised, first)
    results = group_security_revisions(inputs)
    assert tuple(map(asdict, results)) == tuple(
        map(asdict, group_security_revisions(inputs[::-1]))
    )
    assert len({g.content_fingerprint for g in results}) == 1
    assert len({g.listing_evidence_id for g in results}) == 2
    by_count = {len(g.observations): g for g in results}
    assert by_count[3].observations == (first, later, other)
    assert by_count[1].observations == (revised,)
    assert by_count[3].observations[0] is first


def test_issuer_and_listing_captures_retained_separately(
    record: SecurityMaster,
) -> None:
    listing = _captured(record, "listing-run", 5)
    issuer = _captured(record, "issuer-run", 6)
    linked = replace(
        listing, issuer_cik="0000001234", issuer_evidence=issuer.evidence
    )
    (group,) = group_security_revisions((linked,))
    assert group.observations[0].evidence is listing.evidence
    assert group.observations[0].issuer_evidence is issuer.evidence
    assert group.issuer_evidence_id == group.listing_evidence_id


def test_compatible_with_4d_projection_without_pit_classification(
    record: SecurityMaster,
) -> None:
    (group,) = group_security_revisions((record,))
    resolved = project_security_binding(group.observations, "CLASS.A", _START)
    assert resolved.status is IdentityStatus.RESOLVED
    assert resolved.evidence_ids == (group.listing_evidence_id,)
    assert group.observations[0].available_at is None
    with pytest.raises(FrozenInstanceError):
        setattr(group, "observations", ())


@pytest.mark.parametrize("value", [None, [], ("wrong",)])
def test_unsupported_input_types_are_rejected(value: object) -> None:
    with pytest.raises(ValueError, match="security revisions require"):
        group_security_revisions(value)


@pytest.mark.parametrize("field", ["security_id", "source_identity"])
def test_unsafe_identifiers_are_rejected_without_echo(
    record: SecurityMaster, field: str
) -> None:
    unsafe = "https://example.invalid/?token=synthetic"
    candidate = replace(record, **{field: unsafe})
    with pytest.raises(ValueError) as error:
        group_security_revisions((candidate,))
    assert str(error.value) == "invalid security revision identifier"


@pytest.mark.parametrize(
    "exchange",
    [
        "New York Stock Exchange",
        "  Bourse (Marché d’actions) / Nord & Sud  ",
        "XNYS",
        None,
        "Exchange\tMain",
        "A" * 129,
    ],
)
def test_group_preserves_approved_exchange_labels(
    record: SecurityMaster, exchange: str | None
) -> None:
    labelled = replace(record, exchange=exchange)
    (group,) = group_security_revisions((labelled,))
    assert group.observations[0] is labelled
    assert asdict(group)["observations"][0]["exchange"] == exchange
    assert (
        SecurityRevisionGroup(
            group.assignment_key,
            group.content_fingerprint,
            group.listing_evidence_id,
            group.issuer_evidence_id,
            (labelled,),
        )
        == group
    )
    projected = project_security_binding(group.observations, "CLASS.A", _START)
    if exchange is None:
        assert projected.status is IdentityStatus.MISSING_REQUIRED_METADATA
    else:
        assert projected.binding is not None
        assert projected.binding.exchange == exchange


@pytest.mark.parametrize("exchange", [42, [], "", " \t\n"])
def test_group_rejects_invalid_exchange_with_sanitized_error(
    record: SecurityMaster, exchange: object
) -> None:
    invalid = replace(record)
    object.__setattr__(invalid, "exchange", exchange)
    with pytest.raises(ValueError) as error:
        group_security_revisions((invalid,))
    assert str(error.value) == "invalid security revision exchange label"


class UnhashableText(str):
    def __eq__(self, other: object) -> bool:
        return super().__eq__(other)


class UnhashableTimestamp(datetime):
    def __eq__(self, other: object) -> bool:
        return super().__eq__(other)

    def isoformat(self, sep: str = "T", timespec: str = "auto") -> str:
        raise AssertionError("timestamp subclass formatter called")


def _with_capture_timestamp(
    record: SecurityMaster, timestamp: datetime
) -> SecurityMaster:
    captured = _captured(record, "run-a", 5)
    raw = captured.evidence.raw_lineage
    assert raw is not None
    evidence = replace(
        captured.evidence, raw_lineage=replace(raw, ingested_at=timestamp)
    )
    return replace(captured, evidence=evidence)


class FailingCaptureTimezone(tzinfo):
    def utcoffset(self, dt: datetime | None) -> timedelta:
        raise RuntimeError("https://example.invalid/?token=synthetic")


class ReportedUtcTimestamp(datetime):
    def utcoffset(self) -> timedelta:
        return timedelta(0)


@pytest.fixture
def broken_timezone_capture(record: SecurityMaster) -> SecurityMaster:
    timestamp = ReportedUtcTimestamp(
        2026, 1, 5, tzinfo=FailingCaptureTimezone()
    )
    return _with_capture_timestamp(record, timestamp)


def test_timezone_callback_failure_is_sanitized_for_all_group_paths(
    record: SecurityMaster, broken_timezone_capture: SecurityMaster
) -> None:
    (group,) = group_security_revisions((_captured(record, "run-a", 5),))
    candidate = broken_timezone_capture
    with pytest.raises(ValueError) as grouped:
        group_security_revisions((candidate,))
    with pytest.raises(ValueError) as direct:
        SecurityRevisionGroup(
            group.assignment_key,
            group.content_fingerprint,
            group.listing_evidence_id,
            group.issuer_evidence_id,
            (candidate,),
        )
    with pytest.raises(ValueError) as replaced:
        replace(group, observations=(candidate,))
    for error in (grouped, direct, replaced):
        assert (
            str(error.value) == "invalid security revision capture timestamp"
        )
        assert error.value.__suppress_context__


def test_capture_deduplication_preserves_valid_zero_offset_timestamp(
    record: SecurityMaster,
) -> None:
    timestamp = datetime(
        2026, 1, 5, tzinfo=timezone(timedelta(0), "Source UTC")
    )
    original = _with_capture_timestamp(record, timestamp)
    equivalent = _with_capture_timestamp(
        record, datetime(2026, 1, 5, tzinfo=timezone.utc)
    )
    later = _captured(record, "run-a", 6)
    (group,) = group_security_revisions((original, equivalent, later))
    assert group.observations == (original, later)
    raw = group.observations[0].evidence.raw_lineage
    assert raw is not None and raw.ingested_at is timestamp


def _unhashable_observation(
    record: SecurityMaster, field: str
) -> SecurityMaster:
    if field == "issuer_cik":
        return replace(
            record,
            issuer_cik=UnhashableText("0000001234"),
            issuer_evidence=record.evidence,
        )
    timestamp = UnhashableTimestamp(2026, 1, 5, tzinfo=timezone.utc)
    return _with_capture_timestamp(record, timestamp)


@pytest.mark.parametrize("field", ["issuer_cik", "ingested_at"])
def test_deduplication_preserves_unhashable_observations(
    record: SecurityMaster, field: str
) -> None:
    candidate = _unhashable_observation(record, field)
    (group,) = group_security_revisions((candidate, replace(candidate)))
    direct = SecurityRevisionGroup(
        group.assignment_key,
        group.content_fingerprint,
        group.listing_evidence_id,
        group.issuer_evidence_id,
        (candidate, candidate),
    )
    replaced = replace(group, observations=(candidate, candidate))
    for result in (group, direct, replaced):
        assert len(result.observations) == 1
        assert result.observations[0] is candidate
        assert result.observations[0].available_at is None


@pytest.mark.parametrize(
    "timestamp",
    [
        42,
        datetime(2026, 1, 5),
        datetime(2026, 1, 5, tzinfo=timezone(timedelta(hours=1))),
    ],
)
def test_invalid_capture_timestamp_is_rejected_safely(
    record: SecurityMaster, timestamp: object
) -> None:
    captured = _captured(record, "run-a", 5)
    raw = captured.evidence.raw_lineage
    assert raw is not None
    object.__setattr__(raw, "ingested_at", timestamp)
    with pytest.raises(ValueError) as error:
        group_security_revisions((captured,))
    assert str(error.value) == "invalid security revision capture timestamp"


def test_deduplication_keeps_swapped_capture_roles(
    record: SecurityMaster,
) -> None:
    first = _captured(record, "run-a", 5)
    second = _captured(record, "run-b", 5)
    linked = replace(
        first, issuer_cik="0000001234", issuer_evidence=second.evidence
    )
    swapped = replace(
        linked, evidence=second.evidence, issuer_evidence=first.evidence
    )
    (group,) = group_security_revisions((swapped, linked, swapped))
    assert group.observations == (linked, swapped)
    assert group == group_security_revisions((linked, swapped))[0]


@pytest.mark.parametrize(
    ("field", "label", "description"),
    [
        ("exchange", "New York Stock Exchange", "exchange label"),
        ("source_symbol", "CLASS.A", "source symbol"),
        ("currency", "CAD", "currency"),
    ],
)
def test_group_rejects_unhashable_text_before_deduplication(
    record: SecurityMaster, field: str, label: str, description: str
) -> None:
    original = replace(record, **{field: label})
    (group,) = group_security_revisions((original,))
    assert getattr(group.observations[0], field) == label
    candidate = replace(original, **{field: UnhashableText(label)})
    with pytest.raises(ValueError) as grouped:
        group_security_revisions((candidate,))
    with pytest.raises(ValueError) as direct:
        SecurityRevisionGroup(
            group.assignment_key,
            group.content_fingerprint,
            group.listing_evidence_id,
            group.issuer_evidence_id,
            (candidate,),
        )
    with pytest.raises(ValueError) as replaced:
        replace(group, observations=(candidate,))
    assert {str(error.value) for error in (grouped, direct, replaced)} == {
        f"invalid security revision {description}"
    }


def test_exchange_fingerprint_uses_exact_text(record: SecurityMaster) -> None:
    first = replace(record, exchange="New York Stock Exchange")
    second = replace(record, exchange="New York  Stock Exchange")
    groups = group_security_revisions((first, second))
    assert groups == group_security_revisions((second, first))
    assert (
        len(groups) == 2
        and groups[0].content_fingerprint != groups[1].content_fingerprint
    )
    assert groups[0].assignment_key == groups[1].assignment_key
    with pytest.raises(
        ValueError, match="security revision group identity mismatch"
    ):
        replace(groups[0], observations=groups[1].observations)


def test_unsafe_assertion_and_capture_identifiers(
    record: SecurityMaster,
) -> None:
    unsafe = "https://example.invalid/?token=synthetic"
    evidence = replace(record.evidence, authority=unsafe)
    for candidate in (
        replace(record, evidence=evidence),
        _captured(record, unsafe, 5),
    ):
        with pytest.raises(ValueError) as error:
            group_security_revisions((candidate,))
        assert str(error.value) == "invalid security revision identifier"
