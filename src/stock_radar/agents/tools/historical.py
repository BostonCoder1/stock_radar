"""Role-scoped access to explicitly eligible, actual historical research data."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from typing import Any

from stock_radar.ingestion.policy.research_eligibility import (
    HistoricalPolicy,
    LABEL,
    ResearchEvidenceError,
)
from stock_radar.ingestion.persistence.research_calculations import (
    research_inputs,
)
from stock_radar.ingestion.persistence.research_readback import (
    research_snapshot,
)
from stock_radar.agents.tools.contracts import canonical_json

Record = dict[str, Any]


@dataclass(frozen=True)
class HistoricalBundle:
    """Immutable serialized handoff; no future outcomes or mutable shared rows."""

    ticker: str
    cutoff: datetime
    policy: HistoricalPolicy
    snapshot_json: str
    inputs_json: str
    digest: str

    @property
    def snapshot(self) -> Record:
        return json.loads(self.snapshot_json)  # type: ignore[no-any-return]

    @property
    def inputs(self) -> Record:
        return json.loads(self.inputs_json)  # type: ignore[no-any-return]


class HistoricalResearchGateway:
    """Explicit research adapter; certified ToolGateway remains unchanged."""

    ALLOWED = frozenset(
        {
            "fundamental",
            "technical",
            "sector_macro",
            "risk",
            "decision",
            "critic",
            "generalist",
        }
    )

    def __init__(
        self,
        database: Path,
        ticker: str,
        cutoff: datetime,
        policy: HistoricalPolicy,
    ) -> None:
        if cutoff.tzinfo is None:
            raise ValueError("timezone-aware cutoff required")
        self._database = database
        self.ticker = ticker
        self.cutoff = cutoff.astimezone(timezone.utc)
        self.policy = policy
        self.calls: list[Record] = []
        self._bundle: HistoricalBundle | None = None

    def load(self) -> HistoricalBundle:
        if self._bundle is None:
            # Reuse a single database snapshot for calculations and citations.
            data = research_snapshot(
                self._database,
                self.ticker,
                self.cutoff,
                allow_assumed=self.policy is HistoricalPolicy.RESEARCH,
            )
            inputs = research_inputs(
                self._database,
                self.ticker,
                self.cutoff,
                allow_assumed=self.policy is HistoricalPolicy.RESEARCH,
                _snapshot=data,
            )
            self._verify_sources(data)
            body = canonical_json(data)
            self._bundle = HistoricalBundle(
                self.ticker,
                self.cutoff,
                self.policy,
                body,
                canonical_json(inputs),
                sha256(body.encode()).hexdigest(),
            )
        return self._bundle

    def read(self, role: str) -> Record:
        if role not in self.ALLOWED:
            raise PermissionError(
                "Historical outcomes and arbitrary tools are not agent-accessible"
            )
        bundle = self.load()
        inputs = bundle.inputs
        source = bundle.snapshot
        shared = {
            "label": (
                LABEL
                if self.policy is HistoricalPolicy.RESEARCH
                else "STRICT_HISTORICAL_PIT"
            ),
            "ticker": self.ticker,
            "cutoff": self.cutoff.isoformat(),
            "evidence_digest": bundle.digest,
            "identity": inputs["identity"],
        }
        if role == "fundamental":
            result = {
                **shared,
                "financial_facts": source["financial_facts"],
                "metrics": inputs["fundamental_metrics"],
            }
        elif role == "technical":
            result = {
                **shared,
                "prices": source["prices"],
                "metrics": inputs["technical"],
            }
        elif role == "sector_macro":
            result = {
                **shared,
                "sector": None,
                "macro": None,
                "reason": "No verified sector/macro observations are supplied",
            }
        elif role == "risk":
            result = {
                **shared,
                "prices": source["prices"],
                "technical": inputs["technical"],
            }
        else:
            result = {
                **shared,
                "technical": inputs["technical"],
                "fundamental": inputs["fundamental_metrics"],
                "price_sources": inputs["price_sources"],
            }
        self.calls.append(
            {
                "role": role,
                "tool": "historical_research_read",
                "cutoff": self.cutoff.isoformat(),
                "evidence_digest": bundle.digest,
                "price_count": (
                    len(source["prices"]) if role != "fundamental" else 0
                ),
                "financial_count": (
                    len(source["financial_facts"])
                    if role == "fundamental"
                    else 0
                ),
            }
        )
        return result

    def _verify_sources(self, snapshot: Record) -> None:
        from stock_radar.ingestion.raw_capture.metadata import (
            iter_source_objects,
        )

        ids = {
            row["raw_payload_id"]
            for kind in ("prices", "financial_facts")
            for row in snapshot[kind]
        }
        reference_ids = set()
        for row in snapshot["prices"]:
            try:
                references = json.loads(
                    row.get("research_source_refs") or "[]"
                )
            except (ValueError, TypeError) as error:
                raise ResearchEvidenceError(
                    "invalid_identity_source_references"
                ) from error
            if not isinstance(references, list) or not all(
                isinstance(value, str) for value in references
            ):
                raise ResearchEvidenceError(
                    "invalid_identity_source_references"
                )
            reference_ids.update(references)
        documents = {}
        with sqlite3.connect(
            self._database.resolve().as_uri() + "?mode=ro", uri=True
        ) as connection:
            for identity in ids | reference_ids:
                row = connection.execute(
                    "SELECT sha256,body FROM raw_payloads WHERE raw_payload_id=?",
                    (identity,),
                ).fetchone()
                if row is None or sha256(row[1]).hexdigest() != row[0]:
                    raise ResearchEvidenceError("corrupt_historical_source")
                try:
                    documents[identity] = json.loads(row[1])
                except (ValueError, UnicodeError):
                    documents[identity] = {}
        bindings = set()
        for identity in reference_ids:
            for node in iter_source_objects(documents[identity]):
                if node.get("ticker") == self.ticker and node.get(
                    "share_class_figi"
                ):
                    kind = "etf" if node.get("type") == "ETF" else "equity"
                    bindings.add(
                        (
                            f"stock-radar-{kind}-{node['share_class_figi']}",
                            node.get("cik"),
                            node.get("primary_exchange"),
                        )
                    )
        if snapshot["prices"] and len(bindings) != 1:
            raise ResearchEvidenceError(
                "missing_or_conflicting_identity_sources"
            )
        for row in snapshot["prices"]:
            if (
                row["research_security_id"],
                row["research_issuer_cik"],
                row["research_exchange_mic"],
            ) not in bindings:
                raise ResearchEvidenceError("conflicting_identity_sources")
            values = [
                Decimal(str(row[key]))
                for key in ("open", "high", "low", "close", "volume")
            ]
            if (
                any(not value.is_finite() for value in values)
                or min(values[:4]) <= 0
                or values[4] < 0
                or values[2] > min(values[0], values[3])
                or values[1] < max(values[0], values[3])
            ):
                raise ResearchEvidenceError("invalid_historical_ohlcv")
            document = documents[row["raw_payload_id"]]
            try:
                bar = document["results"][row["record_index"]]
                if document.get("ticker") != self.ticker or any(
                    Decimal(str(bar[key])) != value
                    for key, value in zip(
                        ("o", "h", "l", "c", "v"), values, strict=True
                    )
                ):
                    raise ResearchEvidenceError(
                        "historical_price_source_mismatch"
                    )
            except (KeyError, IndexError, TypeError) as error:
                raise ResearchEvidenceError(
                    "historical_price_source_mismatch"
                ) from error
        for row in snapshot["financial_facts"]:
            value = Decimal(str(row["value"]))
            if not value.is_finite():
                raise ResearchEvidenceError(
                    "invalid_historical_financial_value"
                )
            document = documents[row["raw_payload_id"]]
            try:
                records = document["facts"][row["taxonomy"]][row["concept"]][
                    "units"
                ][row["unit"]]
                matches = [
                    record
                    for record in records
                    if record.get("accn") == row["accession_number"]
                    and record.get("start") == row["period_start"]
                    and record.get("end") == row["period_end"]
                    and Decimal(str(record["val"])) == value
                ]
                if (
                    str(document["cik"]).zfill(10) != row["issuer_cik"]
                    or not matches
                ):
                    raise ResearchEvidenceError(
                        "historical_financial_source_mismatch"
                    )
            except (KeyError, TypeError) as error:
                raise ResearchEvidenceError(
                    "historical_financial_source_mismatch"
                ) from error
