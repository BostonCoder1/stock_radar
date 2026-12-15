"""Fundamental retrieval through the shared graph and gateway."""

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
import socket

import pytest

from stock_radar.agents.fundamental.contracts import (
    Concept,
    ConceptSelection,
    CoverageCode,
    FiscalSelection,
    FundamentalEvidenceBundle,
    FundamentalQuery,
    FundamentalRetrieval,
    PeriodType,
    RetrievalStatus,
)
from stock_radar.agents.fundamental.retrieval import retrieve_fundamentals
from stock_radar.agents.harness.bundles import MemoryEntry, OBSERVATION_VALUE
from stock_radar.agents.harness.contracts import (
    ArchiveWalkthroughRequest,
    Experiment,
    ResearchRunRequest,
    Role,
    RunManifest,
    RunPolicy,
)
from stock_radar.agents.harness.evidence import (
    IdentityStatus,
    TargetVerification,
)
from stock_radar.agents.harness.state import Phase, StopReason
from stock_radar.agents.tools import gateway
from stock_radar.agents.tools.contracts import (
    ErrorCode,
    FilingArgs,
    FinancialArgs,
    Provenance,
    ReadRows,
    ReadTarget,
    RejectedRead,
    ToolId,
)
from stock_radar.ingestion.persistence.financial_readback import (
    FilingRow,
    FinancialPeriodRow,
)


CIK = "0000789019"
SID = "stock-radar-equity-BBG001S5TD05"
NOW = datetime(2026, 12, 9, 23, tzinfo=timezone.utc)
FILED = date(2026, 11, 1)
ACCESSION = "0000950170-25-010491"
HASH = "a" * 64
DB = Path(__file__).resolve().parents[2] / "data/stock_radar.sqlite"
TOOLS = (ToolId.FINANCIAL_FACTS.value, ToolId.SEC_FILINGS.value)


def _clock() -> int:
    return 0


def _manifest(
    *,
    historical: bool = False,
    calls: int = 16,
    tools: tuple[str, ...] = TOOLS,
    run_id: str = "fundamental",
) -> RunManifest:
    req = _request(historical, run_id)
    policy = RunPolicy(
        "policy",
        "v1",
        16,
        calls,
        10,
        100,
        10,
        1,
        0,
        (Role.FUNDAMENTAL,),
        tools,
    )
    return RunManifest(
        req, HASH, HASH, policy, "schema", "code", "calc", "none", "none"
    )


def _request(
    historical: bool, run_id: str
) -> ResearchRunRequest | ArchiveWalkthroughRequest:
    if historical:
        return ResearchRunRequest(
            run_id, SID, NOW, Experiment.E3, "data", "strategy"
        )
    return ArchiveWalkthroughRequest(run_id, CIK, "data", "strategy")


def _target(historical: bool = False) -> TargetVerification:
    return TargetVerification(
        SID if historical else None,
        CIK,
        IdentityStatus.VERIFIED,
        NOW.date() if historical else None,
        HASH,
    )


def _source(row: FilingRow | FinancialPeriodRow) -> Provenance:
    return Provenance(
        "sec_edgar",
        row.observation_id,
        row.revision_id,
        row.raw_payload_id,
        HASH,
        "provider-run",
        "request",
        1,
        "0",
        row.source_record_key,
        row.source_revision_fingerprint,
        row.pit_status,
        row.available_at,
    )


_EPS_FIELDS = (
    "us-gaap",
    Concept.DILUTED_EPS.value,
    "eps",
    Decimal("1.1234567890123456789"),
    "USD/shares",
    2026,
    "Q1",
    "duration",
)

_EPS_SOURCE = (
    "10-Q",
    ACCESSION,
    "rev-1",
    "eps-key",
    "raw",
    "pit_unknown",
    None,
    "eps-current",
    "fingerprint",
)


def _eps_base() -> FinancialPeriodRow:
    return FinancialPeriodRow(
        CIK,
        None,
        *_EPS_FIELDS,
        date(2026, 7, 1),
        date(2026, 9, 30),
        FILED,
        *_EPS_SOURCE,
        filing_observation_id="filing-obs",
        observation_fy=2027,
        observation_fp="Q1",
        fiscal_status="verified",
        period_type="quarter",
        filing_relation="current",
    )


def _filing() -> FilingRow:
    return FilingRow(
        CIK,
        ACCESSION,
        "10-Q",
        FILED,
        date(2026, 9, 30),
        None,
        None,
        "file-rev",
        "filing-key",
        "raw",
        "pit_unknown",
        None,
        "filing-obs",
        "filing-fp",
    )


def _quarter_prior() -> FinancialPeriodRow:
    return replace(
        _eps_base(),
        period_start=date(2025, 7, 1),
        period_end=date(2025, 9, 30),
        observation_fy=2026,
        filing_relation="comparative",
        observation_id="prior-q",
        source_record_key="prior-key",
    )


def _other_eps() -> tuple[FinancialPeriodRow, ...]:
    return _annual(), _ytd(), _unresolved()


def _annual() -> FinancialPeriodRow:
    return replace(
        _eps_base(),
        period_type="annual",
        observation_fp="FY",
        observation_fy=2026,
        period_start=date(2025, 7, 1),
        period_end=date(2026, 6, 30),
        observation_id="annual",
        source_record_key="annual-key",
    )


def _ytd() -> FinancialPeriodRow:
    return replace(
        _eps_base(),
        period_type="ytd",
        observation_fp="Q3",
        period_start=date(2025, 7, 1),
        period_end=date(2026, 3, 31),
        observation_id="ytd",
        source_record_key="ytd-key",
    )


def _unresolved() -> FinancialPeriodRow:
    return replace(
        _eps_base(),
        period_type="unresolved",
        fiscal_status="unresolved",
        observation_fy=None,
        observation_fp=None,
        observation_id="unresolved",
        source_record_key="unresolved-key",
        accession_number="0000950170-25-000000",
    )


def _asset() -> FinancialPeriodRow:
    return replace(
        _eps_base(),
        concept=Concept.ASSETS.value,
        canonical_metric="assets",
        unit="USD",
        period_kind="instant",
        period_type="instant",
        period_start=None,
        observation_id="assets",
        source_record_key="assets-key",
    )


def _matches(
    row: FinancialPeriodRow | FilingRow, args: FinancialArgs | FilingArgs
) -> bool:
    if args.revision_id is not None and row.revision_id != args.revision_id:
        return False
    if isinstance(args, FinancialArgs) and isinstance(row, FinancialPeriodRow):
        return row.concept == args.concept and args.unit in (None, row.unit)
    if isinstance(args, FilingArgs) and isinstance(row, FilingRow):
        return args.form == row.form_type and args.accession in (
            None,
            row.accession_number,
        )
    return False


@pytest.fixture
def setup(monkeypatch: pytest.MonkeyPatch) -> list[FinancialArgs | FilingArgs]:
    calls: list[FinancialArgs | FilingArgs] = []
    monkeypatch.setattr(gateway, "verified_target", _resolve)
    monkeypatch.setattr(socket.socket, "connect", _forbid)
    return calls


def _forbid(*args: object, **kwargs: object) -> None:
    raise AssertionError("unexpected network access")


def _resolve(db: Path, target: TargetVerification) -> ReadTarget:
    if target.security_id:
        return ReadTarget(CIK, SID, "MSFT", "XNAS", NOW.date(), "binding")
    return ReadTarget(CIK, None)


def _stub(
    monkeypatch: pytest.MonkeyPatch,
    calls: list[FinancialArgs | FilingArgs],
    data: tuple[FinancialPeriodRow | FilingRow, ...],
) -> None:
    def read(
        db: Path,
        target: ReadTarget,
        args: FinancialArgs | FilingArgs,
        cutoff: datetime | None,
    ) -> ReadRows:
        calls.append(args)
        matched = tuple(row for row in data if _matches(row, args))
        if not matched:
            code = (
                ErrorCode.REVISION_UNAVAILABLE
                if args.revision_id
                else ErrorCode.EVIDENCE_UNAVAILABLE
            )
            raise RejectedRead(code)
        return ReadRows(matched, tuple(_source(row) for row in matched))

    monkeypatch.setattr(gateway, "_read_tool", read)


def _query(
    *concepts: Concept, fiscal: FiscalSelection = FiscalSelection()
) -> FundamentalQuery:
    return FundamentalQuery(
        tuple(ConceptSelection(concept) for concept in concepts),
        fiscal=fiscal,
        filings=(FilingArgs(form="10-Q"),),
    )


def _run(
    query: FundamentalQuery,
    *,
    historical: bool = False,
    run_id: str = "fundamental",
) -> FundamentalRetrieval:
    return retrieve_fundamentals(
        _manifest(historical=historical, run_id=run_id),
        _target(historical),
        query,
        clock=_clock,
    )


def _fields(entry: MemoryEntry) -> dict[str, OBSERVATION_VALUE]:
    return dict(entry.observation.fields)


def _codes(outcome: FundamentalRetrieval) -> set[CoverageCode]:
    return {issue.code for issue in outcome.bundle.coverage}


def test_period_semantics_and_partial_coverage(
    setup: list[FinancialArgs | FilingArgs],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub(
        monkeypatch,
        setup,
        (_eps_base(), _quarter_prior(), *_other_eps(), _asset(), _filing()),
    )
    query = _query(Concept.DILUTED_EPS, Concept.ASSETS, Concept.LONG_TERM_DEBT)
    output = _run(query)
    _assert_period_coverage(output)


def _assert_period_coverage(output: FundamentalRetrieval) -> None:
    bundle = output.bundle
    assert output.execution.result.status is Phase.ABSTAIN
    assert output.execution.result.stop_reason is StopReason.RETRIEVAL_ONLY
    assert output.execution.result.proposal is None
    _assert_fact_shapes(bundle)
    assert [group.period_type for group in bundle.comparable] == ["quarter"]
    assert (
        sum(link.filing_evidence_id is not None for link in bundle.links) == 5
    )
    assert {
        CoverageCode.MISSING_CONCEPT,
        CoverageCode.MISSING_FILING,
        CoverageCode.UNRESOLVED_PERIOD,
    } <= _codes(output)


def _assert_fact_shapes(bundle: FundamentalEvidenceBundle) -> None:
    assert len(bundle.facts) == 6 and bundle.available_concepts == (
        "Assets",
        "EarningsPerShareDiluted",
    )
    assert {_fields(row)["period_type"] for row in bundle.facts} == {
        "instant",
        "quarter",
        "annual",
        "ytd",
        "unresolved",
    }
    assert any(
        _fields(row)["filing_relation"] == "comparative"
        for row in bundle.facts
    )


def test_fiscal_selection_uses_observation_year_not_filing_year(
    setup: list[FinancialArgs | FilingArgs],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub(
        monkeypatch,
        setup,
        (_eps_base(), _quarter_prior(), *_other_eps(), _filing()),
    )
    query = _query(
        Concept.DILUTED_EPS,
        fiscal=FiscalSelection(2027, "Q1", PeriodType.QUARTER),
    )
    output = _run(query)
    (entry,) = output.bundle.facts
    fields = _fields(entry)
    assert fields["observation_fy"] == 2027 and fields["fiscal_year"] == 2026
    assert fields["value"] == Decimal("1.1234567890123456789")
    assert "1.1234567890123456789" in output.bundle.to_json()


def test_exact_pointer_missing_leaves_fact_valid(
    setup: list[FinancialArgs | FilingArgs],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub(
        monkeypatch,
        setup,
        (_eps_base(), replace(_filing(), observation_id="unlinked")),
    )
    output = _run(_query(Concept.DILUTED_EPS))
    assert len(output.bundle.facts) == 1
    assert output.bundle.links[0].filing_evidence_id is None
    assert CoverageCode.MISSING_FILING in _codes(output)


def test_exact_revision_and_distinct_revisions_remain_visible(
    setup: list[FinancialArgs | FilingArgs],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    later = replace(_eps_base(), observation_id="eps-v2", revision_id="rev-2")
    _stub(monkeypatch, setup, (_eps_base(), later, _filing()))
    query = _query(Concept.DILUTED_EPS)
    all_rows = _run(query)
    assert [row.provenance.revision_id for row in all_rows.bundle.facts] == [
        "rev-1",
        "rev-2",
    ]
    assert _revisions(_with_revision(query, "rev-1")) == ["rev-1"]
    assert CoverageCode.UNSUPPORTED_REVISION in _codes(
        _run(_with_revision(query, "absent"))
    )


def _with_revision(query: FundamentalQuery, revision: str) -> FundamentalQuery:
    return replace(
        query,
        concepts=(
            ConceptSelection(Concept.DILUTED_EPS, revision_id=revision),
        ),
    )


def _revisions(query: FundamentalQuery) -> list[str]:
    return [row.provenance.revision_id for row in _run(query).bundle.facts]


def test_incompatible_units_and_deduplication(
    setup: list[FinancialArgs | FilingArgs],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = replace(_quarter_prior(), unit="EUR/shares")
    _stub(monkeypatch, setup, (_eps_base(), other, _filing()))
    query = replace(
        _query(Concept.DILUTED_EPS),
        filings=(
            FilingArgs(form="10-Q"),
            FilingArgs(form="10-Q", accession=ACCESSION),
        ),
    )
    output = _run(query)
    assert len(output.bundle.filings) == 1
    assert CoverageCode.INCOMPATIBLE_UNITS in _codes(output)
    assert output.bundle.comparable == ()


@pytest.mark.parametrize("known", [None, NOW + timedelta(seconds=1), NOW])
def test_historical_evidence_requires_eligible_availability(
    setup: list[FinancialArgs | FilingArgs],
    monkeypatch: pytest.MonkeyPatch,
    known: datetime | None,
) -> None:
    status = "pit_eligible" if known else "pit_unknown"
    row = replace(_eps_base(), available_at=known, pit_status=status)
    _stub(monkeypatch, setup, (row,))
    query = replace(_query(Concept.DILUTED_EPS), filings=())
    output = _run(query, historical=True)
    if known == NOW:
        assert len(output.bundle.facts) == 1
        assert "filing_observation_id" not in _fields(output.bundle.facts[0])
    else:
        assert output.bundle.status is RetrievalStatus.PIT_INELIGIBLE
        assert output.bundle.facts == ()


def test_missing_data_and_identity_are_distinct(
    setup: list[FinancialArgs | FilingArgs],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub(monkeypatch, setup, ())
    query = _query(Concept.DILUTED_EPS)
    assert _run(query).bundle.status is RetrievalStatus.NO_DATA
    invalid = replace(_target(), issuer_cik="0000000042")
    wrong = retrieve_fundamentals(_manifest(), invalid, query, clock=_clock)
    assert wrong.bundle.status is RetrievalStatus.IDENTITY_UNRESOLVED


def test_conflicting_identity_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def conflict(*args: object) -> ReadTarget:
        raise RejectedRead(ErrorCode.IDENTITY_CONFLICT)

    monkeypatch.setattr(gateway, "verified_target", conflict)
    output = _run(_query(Concept.ASSETS), historical=True)
    assert output.bundle.status is RetrievalStatus.IDENTITY_UNRESOLVED
    assert output.execution.attempts == 1


def test_permission_and_budget_fail_closed(
    setup: list[FinancialArgs | FilingArgs],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub(monkeypatch, setup, (_eps_base(), _filing()))
    query = _query(Concept.DILUTED_EPS)
    denied = retrieve_fundamentals(
        _manifest(tools=()), _target(), query, clock=_clock
    )
    assert CoverageCode.PERMISSION_DENIED in _codes(denied) and setup == []
    budget = retrieve_fundamentals(
        _manifest(calls=1), _target(), query, clock=_clock
    )
    assert CoverageCode.BUDGET_EXHAUSTED in _codes(budget)
    assert len(budget.bundle.facts) == 1 and len(setup) == 1


def test_timeout_never_releases_late_evidence(
    setup: list[FinancialArgs | FilingArgs],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    elapsed = 0

    def read(*args: object) -> ReadRows:
        nonlocal elapsed
        elapsed = 10_000_000
        row = _eps_base()
        return ReadRows((row,), (_source(row),))

    monkeypatch.setattr(gateway, "_read_tool", read)
    output = retrieve_fundamentals(
        _manifest(),
        _target(),
        _query(Concept.DILUTED_EPS),
        clock=lambda: elapsed,
    )
    assert CoverageCode.TIMEOUT in _codes(output)
    assert not output.bundle.facts


def test_order_replay_and_independent_runs(
    setup: list[FinancialArgs | FilingArgs],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub(
        monkeypatch,
        setup,
        (_quarter_prior(), _asset(), _eps_base(), _filing()),
    )
    left = _run(_query(Concept.DILUTED_EPS, Concept.ASSETS))
    right = _run(_query(Concept.ASSETS, Concept.DILUTED_EPS))
    assert left.bundle.to_json() == right.bundle.to_json()
    assert len(setup) == 6
    foreign = _run(
        _query(Concept.ASSETS, Concept.DILUTED_EPS), run_id="independent"
    )
    assert foreign.bundle.digest != left.bundle.digest and len(setup) == 9


def test_output_record_cap_is_explicit(
    setup: list[FinancialArgs | FilingArgs],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub(monkeypatch, setup, (_eps_base(), _quarter_prior(), _filing()))
    output = _run(replace(_query(Concept.DILUTED_EPS), max_records=1))
    assert CoverageCode.RECORD_LIMIT in _codes(output)
    assert not output.bundle.facts and not output.bundle.filings


@pytest.mark.local_evidence
def test_msft_archive_and_strict_history_leave_database_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = sha256(DB.read_bytes()).hexdigest()
    monkeypatch.setattr(socket.socket, "connect", _forbid)
    archive = _run(_query(Concept.ASSETS, Concept.DILUTED_EPS))
    assert archive.bundle.available_concepts == (
        "Assets",
        "EarningsPerShareDiluted",
    )
    assert len(archive.bundle.facts) == 45 and len(archive.bundle.filings) == 6
    assert all(
        row.reference.known_at is None
        and row.reference.pit_status.value == "pit_unknown"
        for row in (*archive.bundle.facts, *archive.bundle.filings)
    )
    assert any(link.filing_evidence_id for link in archive.bundle.links)
    assert archive.execution.result.proposal is None
    strict = _run(_query(Concept.ASSETS), historical=True)
    assert strict.bundle.status is RetrievalStatus.IDENTITY_UNRESOLVED
    assert not strict.bundle.facts and not strict.execution.result.references
    assert sha256(DB.read_bytes()).hexdigest() == before
