"""Deterministic reporting and publication of completed research artifacts."""

from dataclasses import asdict, dataclass
from decimal import Decimal, localcontext
from os import fsync, link
from pathlib import Path
from tempfile import NamedTemporaryFile

from stock_radar.agents.harness.contracts import Experiment
from stock_radar.agents.tools.contracts import canonical_json, fingerprint
from stock_radar.application import ExecutionResult

from .contracts import PRECISION, SIMULATED
from .portfolio import PortfolioReplay, PortfolioTransition
from .scoring import ExperimentSummary, ScoredExperiment, SimulatedTrade


@dataclass(frozen=True, slots=True)
class ArmReport:
    arm: Experiment
    outcome_digest: str
    summary: ExperimentSummary | None
    net_return: Decimal
    maximum_drawdown: Decimal
    execution_cost: Decimal
    exchanged_notional: Decimal
    turnover_denominator: Decimal
    turnover: Decimal
    trade_count: int
    portfolio_abstentions: int | None = None


@dataclass(frozen=True, slots=True)
class ExecutionArtifact:
    execution: ExecutionResult
    arms: tuple[ArmReport, ...]
    unavailable: tuple[str, ...]
    schema_version: str = "9b-v1"
    label: str = SIMULATED

    @property
    def digest(self) -> str:
        return fingerprint(asdict(self))

    def to_json(self) -> str:
        return canonical_json(asdict(self) | {"digest": self.digest})


def build_artifact(result: ExecutionResult) -> ExecutionArtifact:
    """Preserve the complete audit while deriving fill-level totals."""
    with localcontext(PRECISION):
        reports = tuple(_research(result, score) for score in result.scores)
        reports += tuple(
            _portfolio(replay, result.manifest.fills.slippage)
            for replay in result.portfolio
        )
    unavailable: tuple[str, ...] = (
        "certified_benchmark_unavailable",
        "latency_not_recorded",
    )
    if result.comparison is None:
        unavailable += ("paired_comparison_unavailable",)
    if not reports or any(
        score.summary.counts.incomplete for score in result.scores
    ):
        unavailable += ("outcome_coverage_incomplete",)
    return ExecutionArtifact(result, reports, unavailable)


def _research(result: ExecutionResult, score: ScoredExperiment) -> ArmReport:
    summary = score.summary
    trades = tuple(row.trade for row in score.results if row.trade is not None)
    notional = sum(map(_trade_notional, trades), Decimal(0))
    funding = result.manifest.fills.capital * summary.case_count
    return ArmReport(
        summary.arm,
        score.outcome_book_digest,
        summary,
        summary.cumulative_return,
        summary.maximum_drawdown,
        sum((trade.friction for trade in trades), Decimal(0)),
        notional,
        funding,
        notional / funding,
        summary.trade_count,
    )


def _trade_notional(trade: SimulatedTrade) -> Decimal:
    return (trade.buy_price + trade.sell_price) * trade.shares


def _portfolio(replay: PortfolioReplay, slippage: Decimal) -> ArmReport:
    rows = replay.transitions
    fills = tuple(row for row in rows if row.execution_price is not None)
    notionals = tuple(map(_portfolio_notional, fills))
    funding = rows[0].opening_nav
    notional = sum(notionals, Decimal(0))
    return ArmReport(
        replay.arm,
        replay.outcome_digest,
        None,
        replay.net_return,
        _drawdown(replay),
        _portfolio_costs(fills, notionals, slippage),
        notional,
        funding,
        notional / funding,
        len(fills),
        sum(row.action.value == "ABSTAIN" for row in rows),
    )


def _portfolio_notional(row: PortfolioTransition) -> Decimal:
    assert row.execution_price is not None
    return abs(row.after.owned - row.before.owned) * row.execution_price


def _portfolio_costs(
    fills: tuple[PortfolioTransition, ...],
    notionals: tuple[Decimal, ...],
    slippage: Decimal,
) -> Decimal:
    return sum(
        (
            _portfolio_cost(row, value, slippage)
            for row, value in zip(fills, notionals, strict=True)
        ),
        Decimal(0),
    )


def _portfolio_cost(
    row: PortfolioTransition, notional: Decimal, slippage: Decimal
) -> Decimal:
    factor = (
        1 + slippage if row.after.owned > row.before.owned else 1 - slippage
    )
    reference_notional = notional / factor
    return row.fee + abs(notional - reference_notional)


def _drawdown(replay: PortfolioReplay) -> Decimal:
    peak = replay.transitions[0].opening_nav
    maximum = Decimal(0)
    for row in replay.transitions:
        peak = max(peak, row.closing_nav)
        maximum = max(maximum, (peak - row.closing_nav) / peak)
    return maximum


def write_artifact(artifact: ExecutionArtifact, destination: Path) -> None:
    """Atomically publish a new file without replacing a previous result."""
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(
            dir=destination.parent, delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write((artifact.to_json() + "\n").encode("utf-8"))
            stream.flush()
            fsync(stream.fileno())
        link(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink()
