"""Validated authorization and execution contracts for simulated transactions."""

from __future__ import annotations

from datetime import datetime, time, timezone
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal

# Provider findings and persisted JSON audits have heterogeneous, versioned fields.
Record = dict[str, Any]

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)


class State(StrEnum):
    DISABLED = "DISABLED"
    READY = "READY"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    STOPPING = "STOPPING"
    STOPPED = "STOPPED"
    KILLED = "KILLED"
    ERROR = "ERROR"


TRANSITIONS = {
    State.DISABLED: {State.READY, State.KILLED},
    State.READY: {State.RUNNING, State.STOPPED, State.KILLED},
    State.RUNNING: {State.PAUSED, State.STOPPING, State.KILLED, State.ERROR},
    State.PAUSED: {State.RUNNING, State.STOPPING, State.KILLED},
    State.STOPPING: {State.STOPPED, State.KILLED},
    State.STOPPED: {State.READY, State.KILLED},
    State.KILLED: {State.DISABLED},
    State.ERROR: {State.STOPPED, State.KILLED},
}


class Config(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        allow_inf_nan=False,
        protected_namespaces=(),
    )
    tickers: list[str] = Field(min_length=1, max_length=20)
    portfolio: str = Field(
        min_length=1, max_length=64, pattern=r"^[A-Za-z0-9 _-]+$"
    )
    capital: Decimal = Field(gt=0, le=100000000)
    max_position: Decimal = Field(gt=0, le=1)
    max_exposure: Decimal = Field(gt=0, le=1)
    max_daily_loss: Decimal = Field(gt=0, le=1)
    max_order: Decimal = Field(gt=0)
    max_daily_trades: int = Field(ge=1, le=1000, strict=True)
    max_positions: int = Field(ge=1, le=20, strict=True)
    quantity: int = Field(ge=1, le=1000000, strict=True)
    interval_seconds: int = Field(ge=5, le=86400, strict=True)
    max_cycles: int = Field(ge=1, le=10000, strict=True)
    architecture: Literal["E1", "E2", "E3", "E4"]
    decision_policy: Literal["historical-research-v1"]
    model_mode: Literal["scripted", "ollama"]
    model: str | None = Field(default=None, max_length=100)
    max_model_calls: int = Field(ge=0, le=10000, strict=True)
    mode: Literal["controlled", "historical", "paper"]
    expires_at: datetime
    max_data_age_seconds: int = Field(ge=1, le=604800, strict=True)
    session_start_utc: time
    session_end_utc: time
    weekdays: list[int] = Field(min_length=1, max_length=7)
    replay_start: datetime | None = None
    replay_end: datetime | None = None
    fee: Decimal = Field(ge=0, le=1000)
    slippage: Decimal = Field(ge=0, lt=1)

    @field_validator("tickers")
    @classmethod
    def symbols(cls, values: list[str]) -> list[str]:
        if any(
            not v.isascii() or not v.isalpha() or not 1 <= len(v) <= 5
            for v in values
        ):
            raise ValueError("Use 1–5 letter security symbols")
        values = [v.upper() for v in values]
        if len(set(values)) != len(values):
            raise ValueError("Duplicate tickers are not permitted")
        return values

    @field_validator("expires_at", "replay_start", "replay_end")
    @classmethod
    def aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            raise ValueError("Explicit timezone required")
        return value.astimezone(timezone.utc) if value else None

    @model_validator(mode="after")
    def compatible(self) -> Config:
        if any(type(v) is not int or v not in range(7) for v in self.weekdays):
            raise ValueError("Weekdays must be integers 0 (Monday) through 6")
        if len(set(self.weekdays)) != len(self.weekdays):
            raise ValueError("Duplicate weekdays")
        if self.session_start_utc.tzinfo or self.session_end_utc.tzinfo:
            raise ValueError(
                "Session times are explicitly UTC, without an offset"
            )
        if self.session_start_utc >= self.session_end_utc:
            raise ValueError(
                "Session end must follow start within the same UTC day"
            )
        if self.architecture == "E1" and self.model_mode != "scripted":
            raise ValueError("E1 is deterministic")
        if self.model_mode == "scripted" and self.model is not None:
            raise ValueError(
                "Offline scripted mode requires model=null; no external model substitution"
            )
        if self.model_mode == "ollama":
            from stock_radar.agents.harness.model import is_ollama_model

            if not self.model or not is_ollama_model(self.model):
                raise ValueError(
                    "Explicit supported local Ollama model required"
                )
        if self.mode == "historical" and (
            not self.replay_start
            or not self.replay_end
            or self.replay_start >= self.replay_end
        ):
            raise ValueError(
                "Historical replay requires increasing timezone-aware start/end"
            )
        if self.mode != "historical" and (
            self.replay_start or self.replay_end
        ):
            raise ValueError("Replay dates belong only to historical replay")
        if self.mode == "controlled" and self.tickers != ["DEMO"]:
            raise ValueError(
                "Controlled fixtures use DEMO, never actual security symbols"
            )
        return self


class Proposal(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        allow_inf_nan=False,
        protected_namespaces=(),
    )
    ticker: str
    action: Literal["BUY", "HOLD", "TRIM", "SELL", "AVOID", "ABSTAIN"]
    quantity: int = Field(ge=0, strict=True)
    price: Decimal = Field(gt=0)
    observed_at: datetime
    available_at: datetime
    cutoff: datetime
    evidence_valid: bool
    risk_passed: bool
    decision_valid: bool
    decision_reference: str = Field(min_length=1, max_length=200)
    reason: str = Field(min_length=1, max_length=1000)
    audit: Record = Field(default_factory=dict)

    @field_validator("observed_at", "available_at", "cutoff")
    @classmethod
    def timestamps(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("Timezone-aware evidence timestamps required")
        return value.astimezone(timezone.utc)
