"""Structural publication claim tests using synthetic observations only."""

from dataclasses import FrozenInstanceError, asdict, replace
from datetime import datetime, timezone, tzinfo

import pytest

from stock_radar.ingestion.contracts.publication_evidence import (
    PublicationArtifactRef,
    PublicationClaim,
    PublicationSemantics,
    PublicationTimestamp,
    TimestampPrecision,
    TimestampTimezone,
)
from stock_radar.ingestion.contracts.quality_pit import (
    RecordRevisionRef,
    RecordType,
    SecurityEvidenceRef,
    SourceLineageLocator,
)

_UNSAFE = "https://example.invalid/?token=synthetic"
_KEY = "v1:" + "a" * 64
_DIGEST = "b" * 64
_CAPTURE = ("synthetic-run", "synthetic-request", "c" * 64)


def _security_revision() -> RecordRevisionRef:
    return RecordRevisionRef(
        RecordType.SECURITY_MASTER,
        ("massive", "listing-1"),
        _KEY,
        "v1:" + _DIGEST,
        1,
        SourceLineageLocator(),
        listing_evidence=SecurityEvidenceRef("evidence-v2." + "d" * 64),
        issuer_evidence=SecurityEvidenceRef("evidence-v2." + "e" * 64),
    )


def _revision(record_type: RecordType) -> RecordRevisionRef:
    if record_type is RecordType.SECURITY_MASTER:
        return _security_revision()
    if record_type is RecordType.PRICE_BAR:
        return RecordRevisionRef(
            record_type,
            ("massive",),
            _KEY,
            _DIGEST,
            1,
            SourceLineageLocator(*_CAPTURE, 0),
        )
    is_fact = record_type is RecordType.FINANCIAL_FACT
    dataset = "companyfacts" if is_fact else "submissions_history"
    branch = ("us-gaap", "SyntheticConcept", "USD/shares") if is_fact else None
    lineage = SourceLineageLocator(
        *_CAPTURE, 0, sec_dataset=dataset, fact_branch=branch
    )
    return RecordRevisionRef(
        record_type, ("sec_edgar",), _KEY, "v1:" + _DIGEST, 1, lineage
    )


@pytest.fixture
def claim() -> PublicationClaim:
    return PublicationClaim(
        _revision(RecordType.PRICE_BAR),
        PublicationSemantics.ORIGINAL_RELEASE,
        "synthetic-authority",
        PublicationArtifactRef("synthetic-source", "artifact:v1"),
        PublicationTimestamp(
            "2026-01-05T14:30:20Z", TimestampPrecision.SECOND
        ),
    )


@pytest.mark.parametrize("record_type", list(RecordType))
@pytest.mark.parametrize("semantics", list(PublicationSemantics))
def test_claim_preserves_revision_without_conferring_trust(
    claim: PublicationClaim,
    record_type: RecordType,
    semantics: PublicationSemantics,
) -> None:
    target = _revision(record_type)
    current = replace(claim, target=target, semantics=semantics)
    assert current.target is target
    assert current.semantics is semantics
    assert asdict(current)["target"] == asdict(target)
    assert replace(current) == current and hash(replace(current)) == hash(
        current
    )
    if record_type is RecordType.SECURITY_MASTER:
        assert target.listing_evidence != target.issuer_evidence
    for attribute in (
        "trusted",
        "verified",
        "classification",
        "available_at",
        "is_evaluator_issued",
    ):
        assert not hasattr(current, attribute)


def test_claim_and_artifact_are_frozen_and_slotted(
    claim: PublicationClaim,
) -> None:
    for value, name in (
        (claim, "authority_id"),
        (claim.artifact, "source"),
        (claim.timestamp, "original"),
    ):
        assert not hasattr(value, "__dict__")
        with pytest.raises(FrozenInstanceError):
            setattr(value, name, "replacement")


class UnsafeRevision(RecordRevisionRef):
    def __eq__(self, other: object) -> bool:
        raise AssertionError("subclass equality called")

    def __hash__(self) -> int:
        raise AssertionError("subclass hashing called")


class UnsafeText(str):
    def __eq__(self, other: object) -> bool:
        raise AssertionError("subclass equality called")


class UnsafeLineage(SourceLineageLocator):
    def __eq__(self, other: object) -> bool:
        raise AssertionError("subclass equality called")


@pytest.fixture
def bogus_revision() -> RecordRevisionRef:
    return UnsafeRevision(
        RecordType.PRICE_BAR,
        (_UNSAFE,),
        _KEY,
        _DIGEST,
        1,
        SourceLineageLocator(),
    )


@pytest.mark.parametrize("direct", [False, True])
def test_revision_subclass_is_rejected_before_comparison(
    claim: PublicationClaim, bogus_revision: RecordRevisionRef, direct: bool
) -> None:
    with pytest.raises(ValueError) as caught:
        if direct:
            PublicationClaim(
                bogus_revision,
                claim.semantics,
                claim.authority_id,
                claim.artifact,
                claim.timestamp,
            )
        else:
            replace(claim, target=bogus_revision)
    assert str(caught.value) == "invalid publication target revision"
    assert _UNSAFE not in repr(claim)
    assert _UNSAFE not in repr(asdict(claim))


@pytest.mark.parametrize(
    "changes",
    [
        {"source_namespace": ("sec_edgar",)},
        {"source_namespace": (_UNSAFE,)},
        {"source_namespace": ("massive", "extra")},
        {"source_namespace": (UnsafeText("massive"),)},
        {"source_revision_fingerprint": "v1:" + _DIGEST},
        {"source_revision_fingerprint": _UNSAFE},
        {"source_revision_fingerprint": UnsafeText(_DIGEST)},
        {"schema_version": 2},
        {"schema_version": True},
        {"lineage": UnsafeLineage()},
        {"lineage": SourceLineageLocator(run_id="partial")},
        {
            "lineage": SourceLineageLocator(
                *_CAPTURE, 0, sec_dataset="submissions"
            )
        },
    ],
)
def test_rejects_incompatible_price_revision_fields(
    claim: PublicationClaim, changes: dict[str, object]
) -> None:
    revision = replace(claim.target, **changes)
    with pytest.raises(ValueError) as caught:
        replace(claim, target=revision)
    assert _UNSAFE not in str(caught.value)


@pytest.mark.parametrize(
    "changes",
    [
        {"target": None},
        {"target": []},
        {"semantics": "original_release"},
        {"artifact": {"source": "synthetic"}},
        {"timestamp": "2026-01-05T14:30:20Z"},
        {"authority_id": _UNSAFE},
        {"authority_id": UnsafeText("authority")},
        {"schema_version": 0},
        {"schema_version": True},
    ],
)
def test_claim_replacement_validates_concrete_inputs(
    claim: PublicationClaim, changes: dict[str, object]
) -> None:
    with pytest.raises(ValueError) as caught:
        replace(claim, **changes)
    assert _UNSAFE not in str(caught.value)


@pytest.mark.parametrize(
    ("original", "precision", "expected"),
    [
        (
            "2026-01-05T14:30:20Z",
            TimestampPrecision.SECOND,
            "2026-01-05T14:30:20+00:00",
        ),
        (
            "2026-01-05T03:25:20+05:30",
            TimestampPrecision.SECOND,
            "2026-01-04T21:55:20+00:00",
        ),
        (
            "2026-01-05T14:30-00:30",
            TimestampPrecision.MINUTE,
            "2026-01-05T15:00:00+00:00",
        ),
        (
            "2026-01-05T14:30:20.123Z",
            TimestampPrecision.MILLISECOND,
            "2026-01-05T14:30:20.123000+00:00",
        ),
        (
            "2026-01-05T14:30:20.123456Z",
            TimestampPrecision.MICROSECOND,
            "2026-01-05T14:30:20.123456+00:00",
        ),
    ],
)
def test_explicit_offset_preserves_original_and_precision(
    original: str, precision: TimestampPrecision, expected: str
) -> None:
    stamp = PublicationTimestamp(original, precision)
    assert stamp.original == original
    assert stamp.precision is precision
    assert stamp.timezone_semantics is TimestampTimezone.EXPLICIT_OFFSET
    assert stamp.utc_timestamp is not None
    assert stamp.utc_timestamp.tzinfo is timezone.utc
    assert stamp.utc_timestamp.isoformat() == expected


@pytest.mark.parametrize(
    ("original", "precision", "semantics"),
    [
        ("2026-01-05", TimestampPrecision.DATE, TimestampTimezone.DATE_ONLY),
        (
            "2026-01-05T14:30:20",
            TimestampPrecision.SECOND,
            TimestampTimezone.OFFSET_FREE,
        ),
        (
            "2026-01-05T14:30:20-00:00",
            TimestampPrecision.SECOND,
            TimestampTimezone.UNKNOWN_OFFSET,
        ),
    ],
)
def test_ambiguous_timestamps_stay_unresolved_after_replacement(
    claim: PublicationClaim,
    original: str,
    precision: TimestampPrecision,
    semantics: TimestampTimezone,
) -> None:
    stamp = replace(claim.timestamp, original=original, precision=precision)
    assert stamp.original == original and stamp.precision is precision
    assert stamp.timezone_semantics is semantics
    assert stamp.utc_timestamp is None


class FailingTimezone(tzinfo):
    def utcoffset(self, dt: datetime | None) -> None:
        raise AssertionError("timezone callback called")


@pytest.mark.parametrize(
    ("original", "precision"),
    [
        ("2026-02-30", TimestampPrecision.DATE),
        ("2026-01-05T14:30Z", TimestampPrecision.SECOND),
        ("2026-01-05T14:30:20.1234Z", TimestampPrecision.MICROSECOND),
        ("2026-01-05T14:30:20.1234567Z", TimestampPrecision.MICROSECOND),
        ("2026-01-05T14:30:20+05:75", TimestampPrecision.SECOND),
        ("2026-01-05T14:30:60Z", TimestampPrecision.SECOND),
        ("2026-01-05T14:30:20 UTC", TimestampPrecision.SECOND),
        ("0001-01-01T00:00:00+01:00", TimestampPrecision.SECOND),
        (UnsafeText("2026-01-05"), TimestampPrecision.DATE),
        (
            datetime(2026, 1, 5, tzinfo=FailingTimezone()),
            TimestampPrecision.SECOND,
        ),
        (_UNSAFE, TimestampPrecision.SECOND),
        ("2026-01-05", "date"),
    ],
)
def test_invalid_timestamp_is_rejected_without_echo_or_callback(
    original: object, precision: object
) -> None:
    with pytest.raises(ValueError) as caught:
        PublicationTimestamp(original, precision)
    assert str(caught.value) == "invalid publication timestamp claim"


def test_artifact_preserves_separate_optional_capture(
    claim: PublicationClaim,
) -> None:
    capture = SourceLineageLocator(
        "evidence-run",
        "evidence-request",
        "f" * 64,
        2,
        sec_dataset="submissions",
    )
    artifact = PublicationArtifactRef(
        "sec_edgar", "artifact:v2", "row:2", _DIGEST, capture
    )
    current = replace(claim, artifact=artifact)
    assert current.artifact.capture is capture
    assert current.target.lineage != capture
    assert asdict(current.artifact)["capture"] == asdict(capture)
    assert (
        claim.artifact.capture is None
        and claim.artifact.content_sha256 is None
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"source": "unsafe source"},
        {"artifact_locator": _UNSAFE},
        {"artifact_locator": "entry#fragment"},
        {"entry_locator": "bad/path"},
        {"entry_locator": []},
        {"content_sha256": "A" * 64},
        {"content_sha256": _DIGEST[:-1]},
        {"content_sha256": UnsafeText(_DIGEST)},
        {"content_sha256": {}},
        {"capture": []},
        {"capture": UnsafeLineage()},
        {"capture": SourceLineageLocator(run_id="missing-rest")},
        {"capture": SourceLineageLocator(*_CAPTURE)},
        {
            "source": "massive",
            "capture": SourceLineageLocator(
                *_CAPTURE, sec_dataset="submissions"
            ),
        },
        {"schema_version": 2},
    ],
)
def test_artifact_replacement_rejects_invalid_metadata(
    claim: PublicationClaim, changes: dict[str, object]
) -> None:
    with pytest.raises(ValueError) as caught:
        replace(claim.artifact, **changes)
    assert _UNSAFE not in str(caught.value)
    assert _UNSAFE not in repr(asdict(claim.artifact))


@pytest.mark.parametrize(
    "field", ["source", "artifact_locator", "entry_locator"]
)
def test_artifact_rejects_credential_identifiers(
    claim: PublicationClaim, field: str
) -> None:
    fields = {"source": "sec_edgar", "artifact_locator": "artifact:v2"}
    fields[field] = "password:123456"
    with pytest.raises(ValueError, match="^invalid publication identifier$"):
        PublicationArtifactRef(**fields)
    with pytest.raises(ValueError, match="^invalid publication identifier$"):
        replace(claim.artifact, **fields)


@pytest.mark.parametrize("authority", ["password:123456", "X-API-Key:123456"])
def test_claim_rejects_credential_authority(
    claim: PublicationClaim, authority: str
) -> None:
    with pytest.raises(ValueError, match="^invalid publication identifier$"):
        PublicationClaim(
            claim.target,
            claim.semantics,
            authority,
            claim.artifact,
            claim.timestamp,
        )
    with pytest.raises(ValueError, match="^invalid publication identifier$"):
        replace(claim, authority_id=authority)
    assert authority not in repr(claim)
    assert authority not in repr(asdict(claim))


@pytest.mark.parametrize("field", ["run_id", "request_id"])
def test_credential_capture_coordinates_rejected(
    claim: PublicationClaim, field: str
) -> None:
    capture = replace(
        claim.target.lineage, **{field: "authorization:Bearer.SYNTHETIC"}
    )
    with pytest.raises(ValueError, match="^invalid publication identifier$"):
        PublicationArtifactRef("massive", "artifact:v2", capture=capture)
    artifact = PublicationArtifactRef("massive", "artifact:v2")
    with pytest.raises(ValueError, match="^invalid publication identifier$"):
        replace(artifact, capture=capture)
    with pytest.raises(ValueError, match="^invalid publication identifier$"):
        replace(claim, target=replace(claim.target, lineage=capture))


@pytest.mark.parametrize("role", ["listing_evidence", "issuer_evidence"])
@pytest.mark.parametrize("index", [1, 2, 3, 4])
def test_credential_security_evidence_coordinates_rejected(
    claim: PublicationClaim, role: str, index: int
) -> None:
    target = _security_revision()
    coordinates = ["massive", *_CAPTURE, "row:0", "2026-01-01T00:00:00+00:00"]
    coordinates[index] = "password:123456"
    evidence = replace(getattr(target, role), capture=tuple(coordinates))
    with pytest.raises(ValueError, match="^invalid publication identifier$"):
        replace(claim, target=replace(target, **{role: evidence}))


def test_credential_security_namespace_rejected(
    claim: PublicationClaim,
) -> None:
    target = replace(
        _security_revision(), source_namespace=("massive", "password:123456")
    )
    with pytest.raises(ValueError, match="^invalid publication identifier$"):
        replace(claim, target=target)


def test_opaque_versioned_identifiers_are_preserved(
    claim: PublicationClaim,
) -> None:
    capture = SourceLineageLocator("run:1", "request:2", _DIGEST, 0)
    artifact = PublicationArtifactRef(
        "massive", "artifact:v2", "row:0", capture=capture
    )
    current = replace(claim, authority_id="authority:v1", artifact=artifact)
    assert current.artifact.capture is capture
    assert "authority:v1" in repr(current)
    assert asdict(current)["artifact"] == asdict(artifact)
