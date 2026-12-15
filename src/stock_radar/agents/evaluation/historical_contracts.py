"""Research execution contracts; no assumed evidence is called certified."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Any

from stock_radar.agents.evaluation.contracts import FillPolicy
from stock_radar.agents.harness.contracts import Experiment
from stock_radar.agents.tools.contracts import canonical_json
from stock_radar.ingestion.policy.research_eligibility import (
    HistoricalPolicy,
    LABEL,
)

Record = dict[str, Any]
VERSION = "historical-research-v1"


def digest(value: object) -> str:
    return sha256(canonical_json(value).encode()).hexdigest()


@dataclass(frozen=True)
class HistoricalRequest:
    ticker: str
    cutoff: datetime
    architecture: Experiment = Experiment.E4
    policy: HistoricalPolicy = HistoricalPolicy.RESEARCH
    quantity: int = 10
    capital: Decimal = Decimal("100000")
    horizon: int = 5
    slippage: Decimal = Decimal("0.001")
    fee: Decimal = Decimal("1")
    max_position: Decimal = Decimal("0.20")
    max_sector: Decimal = Decimal("0.30")
    minimum_liquidity: Decimal = Decimal("1000000")
    max_market_age_seconds: int = 604800
    mode: str = "scripted"
    model: str | None = None
    timeout_ms: int = 10000

    def __post_init__(self) -> None:
        if self.cutoff.tzinfo is None:
            raise ValueError("timezone-aware cutoff required")
        object.__setattr__(
            self, "cutoff", self.cutoff.astimezone(timezone.utc)
        )
        if (
            not self.ticker.isascii()
            or not self.ticker.isalpha()
            or not 1 <= len(self.ticker) <= 5
        ):
            raise ValueError("valid ticker required")
        object.__setattr__(self, "ticker", self.ticker.upper())
        if (
            type(self.architecture) is not Experiment
            or type(self.policy) is not HistoricalPolicy
        ):
            raise ValueError(
                "explicit architecture and historical eligibility policy required"
            )
        if self.architecture is Experiment.E1 and self.mode != "scripted":
            raise ValueError(
                "E1 remains deterministic and does not use model inference"
            )
        if (
            self.mode not in ("scripted", "ollama")
            or self.mode == "ollama"
            and not self.model
        ):
            raise ValueError("supported offline model selection required")
        if type(self.quantity) is not int or not 1 <= self.quantity <= 1000000:
            raise ValueError("positive bounded integer quantity required")
        for number in (
            self.capital,
            self.slippage,
            self.fee,
            self.max_position,
            self.max_sector,
            self.minimum_liquidity,
        ):
            if (
                type(number) is not Decimal
                or not number.is_finite()
                or number < 0
            ):
                raise ValueError(
                    "finite nonnegative decimal configuration required"
                )
        if (
            self.capital <= 0
            or not 0 < self.max_position <= 1
            or not 0 < self.max_sector <= 1
        ):
            raise ValueError(
                "positive capital and fractional exposure limits required"
            )
        if (
            type(self.max_market_age_seconds) is not int
            or self.max_market_age_seconds < 0
            or not 1 <= self.timeout_ms <= 120000
        ):
            raise ValueError("bounded age and timeout required")
        self.fills

    @property
    def fills(self) -> FillPolicy:
        return FillPolicy(
            "USD",
            self.quantity,
            self.capital,
            self.horizon,
            self.slippage,
            self.fee,
        )

    @property
    def label(self) -> str:
        return (
            LABEL
            if self.policy is HistoricalPolicy.RESEARCH
            else "STRICT_HISTORICAL_PIT"
        )


@dataclass(frozen=True)
class ResearchFinding:
    role: str
    choice: str
    claim_ids: tuple[str, ...]
    reason: str
    label: str


@dataclass(frozen=True)
class FrozenHistoricalDecision:
    """Immutable decision; evaluator independently checks the sealed digest."""

    request: HistoricalRequest
    action: str
    quantity: int
    reason: str
    security_id: str | None
    evidence_digest: str
    claim_ids: tuple[str, ...]
    risk_json: str
    findings: tuple[ResearchFinding, ...]
    critic_json: str
    audit_json: str
    digest: str = ""

    @property
    def payload(self) -> Record:
        return {
            key: value
            for key, value in asdict(self).items()
            if key != "digest"
        }

    def verify(self) -> None:
        if not self.digest or self.digest != digest(self.payload):
            raise ValueError("frozen_decision_digest_mismatch")
