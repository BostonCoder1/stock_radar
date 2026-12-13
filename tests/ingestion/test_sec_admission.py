"""Exercise archived SEC admission through the existing ingestion components."""

from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
import sqlite3

import pytest
from acquisition_helpers import (
    FakeClock,
    ScriptedTransport,
    json_response,
    validated_request,
)

from stock_radar.ingestion.daily_ingestion import _commit_sec_selection
from stock_radar.ingestion.acquisition.workflow import Acquirer
from stock_radar.ingestion.contracts.acquisition_policy import (
    AcquisitionPolicy,
)
from stock_radar.ingestion.contracts.financial_fact import FinancialFact
from stock_radar.ingestion.contracts.provider_types import Provider, Scope
from stock_radar.ingestion.contracts.raw_capture import (
    RawBatchUnavailableError,
    RawCaptureError,
)
from stock_radar.ingestion.normalization.sec.admission import (
    SecAdmittedRow,
    normalize_archived_sec_row,
    reverify_archived_sec_row,
)
from stock_radar.ingestion.persistence.sqlite_store import (
    CanonicalStorageError,
    SqliteCanonicalStore,
)
from stock_radar.ingestion.sec_evidence_plan import SecHistoryAuthorization
from stock_radar.ingestion.raw_capture.sec_admission import (
    SecAdmissionSelection,
)
from stock_radar.ingestion.raw_capture.sqlite_store import (
    SqliteRawStore,
    read_sec_inventory_archive,
)
from stock_radar.ingestion.raw_capture.workflow import capture_raw

CIK = "0000320193"
ACCESSION = "0000320193-25-000079"
DAY = date(2025, 10, 31)
BRANCH = ("us-gaap", "Assets", "USD")


def _capture(path: Path, name: str, scope: Scope, body: object) -> str:
    validated = validated_request(Provider.SEC_EDGAR, scope, attempts=1)
    request = replace(validated.request, run_id=name)
    transport = ScriptedTransport([json_response(body)])
    acquirer = Acquirer(transport, AcquisitionPolicy(max_pages=1), FakeClock())
    result = acquirer.acquire(replace(validated, request=request))
    return capture_raw(result, SqliteRawStore(path)).raw_payload_ids[0]


def _root(
    form: str = "10-K",
    history: tuple[object, ...] = (),
    accession: str = ACCESSION,
) -> dict[str, object]:
    columns = {
        "accessionNumber": [accession],
        "form": [form],
        "filingDate": [DAY.isoformat()],
        "reportDate": ["2025-09-27"],
        "acceptanceDateTime": ["2025-10-31T12:00:00Z"],
        "primaryDocument": ["aapl-20250927.htm"],
    }
    return {"cik": CIK, "filings": {"recent": columns, "files": history}}


def _facts(*values: object, accession: str = ACCESSION) -> dict[str, object]:
    rows = [
        {
            "val": value,
            "end": "2025-09-27",
            "filed": DAY.isoformat(),
            "accn": accession,
            "form": "10-K",
        }
        for value in values
    ]
    return {
        "cik": CIK,
        "facts": {"us-gaap": {"Assets": {"units": {"USD": rows}}}},
    }


def _filing(path: Path, body: object) -> SecAdmissionSelection:
    payload = _capture(path, "filings", Scope.FILINGS, body)
    return SecAdmissionSelection(CIK, DAY, DAY, payload, payload, ACCESSION, 0)


def _fact(
    path: Path,
    selection: SecAdmissionSelection,
    body: object,
    name: str = "facts",
) -> SecAdmissionSelection:
    payload = _capture(path, name, Scope.FINANCIAL_FACTS, body)
    return replace(selection, source_payload_id=payload, fact_branch=BRANCH)


@pytest.fixture
def filing(tmp_path: Path) -> tuple[Path, SecAdmissionSelection]:
    path = tmp_path / "raw.sqlite"
    return path, _filing(path, _root())


@pytest.mark.parametrize("financial", [False, True])
def test_proof_round_trip_and_receipt_immutability(
    filing: tuple[Path, SecAdmissionSelection], financial: bool
) -> None:
    path, selection = filing
    if financial:
        selection = _fact(path, selection, _facts(100))
    original = read_sec_inventory_archive(path)
    admitted = normalize_archived_sec_row(selection, (path,))
    assert (
        admitted.proof == normalize_archived_sec_row(selection, (path,)).proof
    )
    store = SqliteCanonicalStore(path)
    receipt = store.commit_archived_sec("pilot", admitted.proof)
    assert receipt == store.commit_archived_sec("pilot", admitted.proof)
    _check_readback(store, receipt.assessment_ids[0], admitted, path)
    assert store.read_write("pilot").assessment_ids == receipt.assessment_ids
    assert read_sec_inventory_archive(path) == original
    with pytest.raises(RawBatchUnavailableError):
        SqliteRawStore(path).load_complete_batch(
            admitted.record.lineage.run_id, "request-2"
        )


def _check_readback(
    store: SqliteCanonicalStore,
    assessment_id: str,
    admitted: SecAdmittedRow,
    path: Path,
) -> None:
    stored = store.read_assessment(assessment_id)
    assert (
        stored.candidate == admitted.record
        and stored.sec_admission == admitted.proof
    )
    assert stored.disposition.classification.value == "pit_unknown"
    assert stored.disposition.available_at is None
    assert (
        reverify_archived_sec_row(admitted.proof, (path,)).record
        == stored.candidate
    )


def test_missing_required_history_or_root(
    tmp_path: Path,
) -> None:
    path = tmp_path / "raw.sqlite"
    descriptor = {
        "name": f"CIK{CIK}-submissions-001.json",
        "filingFrom": DAY.isoformat(),
        "filingTo": DAY.isoformat(),
        "filingCount": 1,
    }
    selection = _filing(path, _root(history=(descriptor,)))
    with pytest.raises(ValueError, match="history page missing"):
        normalize_archived_sec_row(selection, (path,))
    with pytest.raises(ValueError, match="payload unavailable"):
        normalize_archived_sec_row(
            replace(selection, root_payload_id="unknown"), (path,)
        )


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"cik": "0000789019"}, "payload unavailable"),
        ({"accession": "0000320193-25-000080"}, "conflicting SEC accession"),
        ({"row_index": 5}, "exact SEC filing row"),
        ({"start": date(2025, 10, 30)}, "window start"),
    ],
)
def test_invalid_filing_selection(
    filing: tuple[Path, SecAdmissionSelection],
    changes: dict[str, object],
    message: str,
) -> None:
    path, selection = filing
    with pytest.raises(ValueError, match=message):
        normalize_archived_sec_row(replace(selection, **changes), (path,))


@pytest.mark.parametrize(
    ("values", "accession", "message"),
    [
        (("not-a-value",), ACCESSION, "exact SEC financial"),
        ((float("inf"),), ACCESSION, "payload unavailable"),
        ((100,), "0000320193-25-000080", "filing linkage differs"),
        ((100, 101), ACCESSION, "ambiguous SEC revisions"),
    ],
)
def test_rejected_observations(
    filing: tuple[Path, SecAdmissionSelection],
    values: tuple[object, ...],
    accession: str,
    message: str,
) -> None:
    path, selection = filing
    selection = _fact(path, selection, _facts(*values, accession=accession))
    with pytest.raises((ValueError, RawCaptureError), match=message):
        normalize_archived_sec_row(selection, (path,))


def test_missing_or_corrupt_supporting_archive(
    filing: tuple[Path, SecAdmissionSelection], tmp_path: Path
) -> None:
    path, selection = filing
    support = tmp_path / "facts.sqlite"
    selection = _fact(support, selection, _facts(100))
    assert (
        normalize_archived_sec_row(
            selection, (path, support)
        ).record.accession_number
        == ACCESSION
    )
    with pytest.raises(RawCaptureError):
        normalize_archived_sec_row(
            selection, (path, tmp_path / "missing.sqlite")
        )
    data = support.read_bytes()
    assert b"Assets" in data
    support.write_bytes(data.replace(b"Assets", b"Xssets", 1))
    with pytest.raises(RawCaptureError):
        normalize_archived_sec_row(selection, (path, support))


def test_distinct_snapshots_preserve_restatements(
    filing: tuple[Path, SecAdmissionSelection],
) -> None:
    path, selection = filing
    first = _fact(path, selection, _facts(100))
    second = _fact(path, selection, _facts(101), "restatement")
    old = normalize_archived_sec_row(first, (path,)).record
    new = normalize_archived_sec_row(second, (path,)).record
    assert old.source_record_key == new.source_record_key
    assert old.source_revision_fingerprint != new.source_revision_fingerprint
    assert isinstance(old, FinancialFact) and old.value == Decimal(100)
    assert isinstance(new, FinancialFact) and new.value == Decimal(101)


def test_amended_accession_is_retained(tmp_path: Path) -> None:
    path = tmp_path / "amendment.sqlite"
    accession = "0000320193-25-000080"
    selection = _filing(path, _root("10-K/A", accession=accession))
    admitted = normalize_archived_sec_row(
        replace(selection, accession=accession), (path,)
    )
    assert admitted.filing.form_type == "10-K/A"
    assert admitted.filing.accession_number == accession


def test_interrupted_commit_rolls_back_and_replays(
    filing: tuple[Path, SecAdmissionSelection], monkeypatch: pytest.MonkeyPatch
) -> None:
    path, selection = filing
    admitted = normalize_archived_sec_row(selection, (path,))
    store = SqliteCanonicalStore(path)

    def interrupt(*args: object) -> None:
        raise sqlite3.OperationalError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(
            "stock_radar.ingestion.persistence.sqlite_store._insert_audit",
            interrupt,
        )
        with pytest.raises(CanonicalStorageError):
            store.commit_archived_sec("interrupted", admitted.proof)
    receipt = store.commit_archived_sec("interrupted", admitted.proof)
    assert receipt == store.commit_archived_sec("interrupted", admitted.proof)
    assert (
        store.read_assessment(receipt.assessment_ids[0]).candidate
        == admitted.record
    )


HISTORY_DESCRIPTOR = {
    "name": f"CIK{CIK}-submissions-001.json",
    "filingFrom": DAY.isoformat(),
    "filingTo": DAY.isoformat(),
    "filingCount": 1,
}


def _capture_history(path: Path) -> tuple[SecAdmissionSelection, str]:
    selection = _filing(path, _root(history=(HISTORY_DESCRIPTOR,)))
    (entry,) = read_sec_inventory_archive(path)
    (parent,) = entry.inspected_pages
    (page,) = entry.run.receipt.pending
    approval = SecHistoryAuthorization(parent.reference, page, page.url)
    request = validated_request(Provider.SEC_EDGAR, Scope.FILINGS, attempts=1)
    request = replace(
        request, request=replace(request.request, start_date=DAY, end_date=DAY)
    )
    columns = _root()["filings"]["recent"]
    transport = ScriptedTransport([json_response(columns)])
    acquirer = Acquirer(transport, AcquisitionPolicy(max_pages=1), FakeClock())
    result = acquirer.acquire_sec_history(request, approval, (path,))
    receipt = capture_raw(result, SqliteRawStore(path))
    assert (
        receipt.error_code == "window_unverified"
        and len(transport.requests) == 1
    )
    return selection, receipt.raw_payload_ids[0]


def test_verified_history_row_and_unadvertised_history_rejection(
    tmp_path: Path,
) -> None:
    path = tmp_path / "history.sqlite"
    selection, history = _capture_history(path)
    admitted = normalize_archived_sec_row(
        replace(selection, source_payload_id=history), (path,)
    )
    assert admitted.filing.lineage.raw_payload_id == history
    other = tmp_path / "other.sqlite"
    unrelated = _capture(other, "other-root", Scope.FILINGS, _root())
    invalid = replace(
        selection, root_payload_id=unrelated, source_payload_id=history
    )
    with pytest.raises(ValueError, match="outside verified inventory"):
        normalize_archived_sec_row(invalid, (path, other))


def test_canonical_fact_reverifies_separate_support_and_owns_source(
    filing: tuple[Path, SecAdmissionSelection], tmp_path: Path
) -> None:
    root, selection = filing
    source = tmp_path / "facts.sqlite"
    selection = _fact(source, selection, _facts(100))
    archived = normalize_archived_sec_row(selection, (source, root))
    store = SqliteCanonicalStore(source)
    receipt = store.commit_archived_sec(
        "linked-proof", archived.proof, (root,)
    )
    stored = store.read_assessment(receipt.assessment_ids[0])
    assert stored.sec_admission == archived.proof
    assert (
        reverify_archived_sec_row(archived.proof, (root, source)).record
        == stored.candidate
    )


def test_operational_sec_replay_imports_support_and_is_idempotent(
    filing: tuple[Path, SecAdmissionSelection], tmp_path: Path
) -> None:
    root, selection = filing
    source, central = tmp_path / "facts.sqlite", tmp_path / "central.sqlite"
    selection = _fact(source, selection, _facts(100))
    store = SqliteCanonicalStore(central)
    archives = (root, source)
    proof = normalize_archived_sec_row(selection, archives).proof
    _commit_sec_selection(selection, central, archives)
    write_id = "sec-daily-" + proof.fingerprint
    first = store.read_write(write_id)
    _commit_sec_selection(selection, central, archives)
    assert store.read_write(write_id) == first
    assert reverify_archived_sec_row(proof, (central,)).proof == proof
