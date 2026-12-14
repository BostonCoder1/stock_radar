from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path

import pytest

from stock_radar.ingestion.contracts.provider_types import Provider, Scope
from stock_radar.ingestion.contracts.security_master import (
    IdentityEvidence,
    SecurityMaster,
)
from stock_radar.ingestion.sec_evidence_plan import (
    FilingRegime,
    SecEvidencePolicy,
    SecTarget,
)
from stock_radar.ingestion.sec_issuer_resolution import (
    SEC_MAPPING_URL,
    SecMappingArchive,
    SecIssuerResolution,
    plan_sec_ticker_evidence,
    resolve_sec_issuer,
)


NOW = datetime(2026, 12, 11, 3, tzinfo=timezone.utc)
MAX_AGE = timedelta(days=7)
ROOT = Path(__file__).resolve().parents[2] / ".validation-evidence"
OFFICIAL = SecMappingArchive(
    ROOT / "sec-company-tickers-exchange.json",
    ROOT / "sec-company-tickers-exchange.metadata.json",
    "d32a0bdcf3627b78ad54445932ff5a2c8b680877a2414e3cf34dae57a2f357f1",
)
COHORT = (
    ("AAPL", "0000320193"),
    ("AMZN", "0001018724"),
    ("CAT", "0000018230"),
    ("COST", "0000909832"),
    ("JPM", "0000019617"),
    ("MSFT", "0000789019"),
    ("NEE", "0000753308"),
    ("PG", "0000080424"),
    ("UNH", "0000731766"),
)
APPLE = (320193, "Apple Inc.", "AAPL", "Nasdaq")


def _archive(
    directory: Path, rows: list[object], **metadata: object
) -> SecMappingArchive:
    directory.mkdir(exist_ok=True)
    body_path = directory / "mapping.json"
    meta_path = directory / "metadata.json"
    body = json.dumps(
        {"fields": ["cik", "name", "ticker", "exchange"], "data": rows}
    ).encode()
    digest = sha256(body).hexdigest()
    proof = {
        "source_url": SEC_MAPPING_URL,
        "http_status": 200,
        "body_complete": True,
        "byte_count": len(body),
        "sha256": digest,
        "retrieved_at_utc": NOW.isoformat(),
    }
    body_path.write_bytes(body)
    meta_path.write_text(json.dumps(proof | metadata), encoding="utf-8")
    return SecMappingArchive(body_path, meta_path, digest)


def _resolve(
    target: SecTarget, *mappings: SecMappingArchive
) -> SecIssuerResolution:
    return resolve_sec_issuer(target, mappings, as_of=NOW, max_age=MAX_AGE)


@pytest.mark.parametrize(("ticker", "cik"), COHORT)
def test_resolves_official_cached_issuer(ticker: str, cik: str) -> None:
    if not OFFICIAL.body.exists():
        pytest.skip("official private mapping unavailable")
    found = _resolve(SecTarget(ticker), OFFICIAL)
    assert found.status == "RESOLVED" and found.cik == cik
    assert (
        found.provenance
        and found.provenance.sha256 == OFFICIAL.approved_sha256
    )


@pytest.mark.parametrize(
    ("symbol", "regime", "status"),
    [
        ("AAPL", None, "MAPPING_EVIDENCE_MISSING"),
        ("SPY", None, "FUND_PERIODIC_FORMS_OUT_OF_SCOPE"),
        ("AMZN", FilingRegime.FUND_TRUST, "FUND_PERIODIC_FORMS_OUT_OF_SCOPE"),
        ("XOM", None, "ISSUER_TRANSITION_UNRESOLVED"),
        ("XYZ", None, "FILING_REGIME_BLOCKED"),
    ],
)
def test_target_boundary(
    symbol: str, regime: FilingRegime | None, status: str
) -> None:
    result = _resolve(SecTarget(symbol, regime))
    assert result.status == status and result.cik is None


@pytest.mark.parametrize(
    ("rows", "status"),
    [
        ([], "TICKER_ABSENT"),
        ([APPLE, (42, "Apple Inc.", "AAPL", None)], "CONFLICTING_CIKS"),
        (
            [APPLE, (320193, "Different issuer", "AAPL", None)],
            "CONFLICTING_ISSUER_NAMES",
        ),
        ([APPLE, APPLE], "RESOLVED"),
    ],
)
def test_duplicate_and_missing_rows(
    tmp_path: Path, rows: list[object], status: str
) -> None:
    assert (
        _resolve(SecTarget(" aapl "), _archive(tmp_path, rows)).status
        == status
    )


@pytest.mark.parametrize(
    ("metadata", "reason"),
    [
        ({"sha256": "bad"}, "checksum mismatch"),
        ({"source_url": ""}, "invalid SEC mapping provenance"),
        ({"retrieved_at_utc": None}, "missing SEC retrieval time"),
        (
            {"retrieved_at_utc": "2026-12-12T00:00:00+00:00"},
            "after the planning time",
        ),
    ],
)
def test_invalid_provenance(
    tmp_path: Path, metadata: dict[str, object], reason: str
) -> None:
    found = _resolve(
        SecTarget("AAPL"), _archive(tmp_path, [APPLE], **metadata)
    )
    assert found.status == "MAPPING_EVIDENCE_BLOCKED"
    assert found.reason and reason in found.reason
    assert found.cik is None


def test_invalid_mapping_structure(tmp_path: Path) -> None:
    found = _resolve(SecTarget("AAPL"), _archive(tmp_path, [["bad"]]))
    assert found.status == "MAPPING_EVIDENCE_BLOCKED"
    assert found.reason == "invalid SEC mapping row"
    assert found.cik is None


def test_source_date_controls_freshness(tmp_path: Path) -> None:
    archive = _archive(
        tmp_path, [APPLE], source_last_modified="Tue, 01 Dec 2026 00:00:00 GMT"
    )
    found = _resolve(SecTarget("AAPL"), archive)
    assert found.status == "MAPPING_REFRESH_NEEDED" and found.cik is None


def test_earlier_verified_mapping_disagreement_blocks(tmp_path: Path) -> None:
    earlier = _archive(
        tmp_path / "prior",
        [(42, "Apple Inc.", "AAPL", None)],
        retrieved_at_utc=(NOW - timedelta(days=1)).isoformat(),
    )
    current = _archive(tmp_path / "current", [APPLE])
    assert (
        _resolve(SecTarget("AAPL"), current, earlier).status
        == "CONFLICTING_CIKS"
    )


def test_approved_assertion_disagreement_blocks(tmp_path: Path) -> None:
    evidence = IdentityEvidence("fixture", "aapl", "v1", "fixture")
    assertion = SecurityMaster(
        "fixture-aapl",
        Provider.MASSIVE,
        "AAPL",
        "fixture",
        evidence,
        issuer_cik="0000000042",
        issuer_evidence=evidence,
    )
    target = SecTarget("AAPL", verified_assertions=(assertion,))
    found = _resolve(target, _archive(tmp_path, [APPLE]))
    assert found.status == "APPROVED_ISSUER_CONFLICT" and found.cik is None


@pytest.fixture
def deny_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected_connection(*args: object, **kwargs: object) -> None:
        pytest.fail("offline planning attempted network access")

    monkeypatch.setattr("socket.create_connection", unexpected_connection)


def test_raw_planner_handoff_is_repeatable_and_read_only(
    tmp_path: Path, deny_network: None
) -> None:
    archive = _archive(tmp_path, [APPLE])
    policy = SecEvidencePolicy(NOW.date(), NOW.date(), NOW, MAX_AGE, MAX_AGE)
    target = SecTarget("AAPL")
    first = plan_sec_ticker_evidence(
        target, policy, (), (archive,), mapping_max_age=MAX_AGE
    )
    assert first == plan_sec_ticker_evidence(
        target, policy, (), (archive,), mapping_max_age=MAX_AGE
    )
    issuer, plan = first
    assert issuer.cik == plan.cik == "0000320193"
    assert {item.scope for item in plan.discovery} == {
        Scope.FILINGS,
        Scope.FINANCIAL_FACTS,
    }
    assert not plan.missing_documents and not target.verified_assertions
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "mapping.json",
        "metadata.json",
    ]


AAPL_ARCHIVES = tuple(
    ROOT / filename
    for filename in (
        "sec-aapl-g7l0vvp1/raw.sqlite",
        "sec-aapl-submissions-refresh-2026-12-09.sqlite",
        "sec-aapl-primary-documents.sqlite",
    )
)


def test_aapl_reuses_existing_raw_documents() -> None:
    if not all(path.is_file() for path in (*AAPL_ARCHIVES, OFFICIAL.body)):
        pytest.skip("private AAPL evidence unavailable")
    policy = SecEvidencePolicy(
        NOW.date().replace(month=10, day=31, year=2025),
        NOW.date().replace(day=9),
        NOW,
        MAX_AGE,
        timedelta(days=30),
    )
    issuer, plan = plan_sec_ticker_evidence(
        SecTarget("AAPL"),
        policy,
        AAPL_ARCHIVES,
        (OFFICIAL,),
        mapping_max_age=MAX_AGE,
    )
    assert issuer.cik == "0000320193"
    assert len(plan.captured_documents) == 5 and not plan.missing_documents
