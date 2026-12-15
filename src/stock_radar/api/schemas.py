"""Typed API response and request contracts."""

from datetime import date, datetime
from enum import StrEnum

from pydantic import BaseModel, Field


class ExperimentArm(StrEnum):
    E1 = "E1"
    E2 = "E2"
    E3 = "E3"
    E4 = "E4"


class RunMode(StrEnum):
    FIXTURE = "fixture"
    OPENAI = "openai"
    OLLAMA = "ollama"


class RunScenario(StrEnum):
    ACCEPT = "accept"
    CRITIC_INCONCLUSIVE = "critic_inconclusive"
    CRITIC_CHALLENGE = "critic_challenge"


class DecisionPolicy(StrEnum):
    ORIGINAL = "original"
    RESEARCH = "research-v1"


class ResearchRunRequest(BaseModel):
    decision_policy: DecisionPolicy = DecisionPolicy.ORIGINAL
    ticker: str = Field(pattern=r"^[A-Z]{1,5}$")
    experiment: ExperimentArm
    mode: RunMode = RunMode.FIXTURE
    scenario: RunScenario = RunScenario.ACCEPT
    model: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9._:/-]{1,96}$"
    )


class ResearchRunAccepted(BaseModel):
    run_id: str
    status: str
    mode: RunMode
    scenario: RunScenario
    experiment: ExperimentArm


class RunRecord(BaseModel):
    decision_policy: DecisionPolicy = DecisionPolicy.ORIGINAL
    run_id: str
    status: str
    ticker: str
    experiment: ExperimentArm
    mode: RunMode
    scenario: RunScenario
    model: str | None = None
    submitted_at: datetime
    result: dict[str, object] | None = None
    error: str | None = None


class PriceRecord(BaseModel):
    ticker: str
    session_date: date
    open: float
    high: float
    low: float
    close: float
    volume: float
    vwap: str | None = None
    transaction_count: int | None = None
    provider: str
    identity_status: str
    security_id: str | None = None
    exchange_mic: str | None = None
    currency: str | None = None
    adjustment_status: str
    source_timestamp_ms: int
    source_record_key: str
    revision_id: str | None = None
    source_revision_fingerprint: str
    raw_payload_id: str
    record_index: int
    retrieved_at: datetime
    pit_status: str
    available_at: datetime | None
    availability_classification: str | None = None
    data_label: str | None = None


class FundamentalRecord(BaseModel):
    metric: str
    value: str
    unit: str
    fiscal_year: int | None
    fiscal_period: str | None
    period_kind: str
    period_start: date | None
    period_end: date
    filing_date: date
    accession_number: str
    revision_id: str
    pit_status: str
    available_at: datetime | None
    accepted_at: datetime | None = None
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    availability_classification: str | None = None
    data_label: str | None = None


class StockRecord(BaseModel):
    ticker: str
    security_id: str | None
    price_rows: int
    first_session: date | None
    last_session: date | None
    pit_eligible_rows: int
    fundamental_rows: int
    identity_status: str
    data_label: str | None = None


class QualityReport(BaseModel):
    database_status: str
    raw_payload_count: int
    stored_price_count: int
    canonical_price_count: int
    unresolved_price_count: int
    filing_count: int
    financial_fact_count: int
    pit_eligible_price_count: int
    pit_unknown_price_count: int
    limitations: list[str]
    data_mode: str = "certified"
    data_label: str | None = None
    simulated_pit_eligible_price_count: int = 0


class ExperimentSummary(BaseModel):
    id: str
    status: str
    scenario: str | None = None
    arms: list[str | None]
    actions: list[str | None]
    risks: list[str | None]
    gates: list[str | None]
    coverage: list[str | None]
    returns: list[str | None]
    critic_revisions: list[int | None]


class HistoricalExecutionRequest(BaseModel):
    """Opt-in real-data research; no paid provider is supported on this route."""

    ticker: str = Field(pattern=r"^[A-Z]{1,5}$")
    decision_timestamp: datetime
    architecture: ExperimentArm = ExperimentArm.E4
    eligibility_policy: str = Field(
        default="research", pattern=r"^(research|strict)$"
    )
    mode: str = Field(default="scripted", pattern=r"^(scripted|ollama)$")
    model: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9._:/-]{1,96}$"
    )
    quantity: int = Field(default=10, ge=1, le=1000000, strict=True)
    capital: str = Field(default="100000", pattern=r"^[0-9]+(?:\.[0-9]+)?$")
    horizon: int = Field(default=5, ge=1, le=252, strict=True)
