"""Bounded execution, durable authorization, and atomic simulated accounting."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
import hashlib
import secrets
from threading import Event, Lock, Thread
from typing import Callable, Protocol
from uuid import uuid4

from .contracts import Config, Proposal, State, TRANSITIONS, Record
from .store import Store, TradingError, encode, utcnow


class Analyzer(Protocol):
    def __call__(
        self,
        config: Config,
        ticker: str,
        cutoff: datetime,
        portfolio: Record,
        reserve: Callable[[], None],
    ) -> Proposal: ...


def number(value: object) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite():
        raise TradingError("Nonfinite portfolio amount")
    return result


def nav(portfolio: Record) -> Decimal:
    return number(portfolio["cash"]) + sum(
        (
            number(p["mark"]) * p["quantity"]
            for p in portfolio["positions"].values()
        ),
        Decimal(0),
    )


def transition(state: Record, target: State, reason: str) -> None:
    current = State(state["state"])
    if target not in TRANSITIONS[current]:
        raise TradingError(f"Cannot transition from {current} to {target}")
    state.update(state=target.value, reason=reason)


class Controller:
    def __init__(
        self,
        store: Store,
        analyzer: Analyzer,
        *,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.store, self.analyzer, self.clock = store, analyzer, clock
        self._cycle_lock = Lock()
        self._wake = Event()
        self._shutdown = Event()
        self._thread: Thread | None = None

    def recover(self) -> None:
        """A worker restart revokes grants; a killed session remains killed."""
        with self.store.transaction() as connection:
            state = self.store.read(connection)
            interrupted = state["state"] in {"RUNNING", "PAUSED", "STOPPING"}
            if interrupted or state["inflight"]:
                state.update(
                    state="STOPPED" if interrupted else state["state"],
                    authorized=False,
                    inflight=None,
                    epoch=state["epoch"] + 1,
                    next_execution=None,
                    reason=(
                        state["reason"]
                        if state["state"] == "KILLED"
                        else "Worker restarted; explicit reauthorization required"
                    ),
                )
                self.store.log(
                    connection,
                    {
                        "event": "restart_revocation",
                        "timestamp": self.clock().isoformat(),
                    },
                )
                self.store.save(connection, state)

    def configure(self, config: Config) -> Record:
        now = self.clock()
        if not now < config.expires_at <= now + timedelta(days=7):
            raise TradingError("Session expiry must be in the next seven days")
        with self.store.transaction() as connection:
            state = self.store.read(connection)
            if state["state"] not in {"DISABLED", "READY", "STOPPED"}:
                raise TradingError(
                    "Stop the session before changing configuration; reset a killed session first"
                )
            if state["inflight"]:
                raise TradingError(
                    "Wait for the cancelled cycle to finish before reconfiguring"
                )
            if (
                config.mode == "historical"
                and config.replay_end is not None
                and config.replay_end > now
            ):
                raise TradingError(
                    "Historical replay end cannot be in the future"
                )
            old = state["portfolio"]
            if old and old.get("execution_mode", config.mode) != config.mode:
                raise TradingError(
                    "A paper ledger cannot mix synthetic, historical, and market modes"
                )
            if old and (
                old["name"] != config.portfolio
                or number(old["starting_capital"]) != config.capital
            ):
                raise TradingError(
                    "Existing paper ledger capital and portfolio name cannot be overwritten"
                )
            if old and not set(old["positions"]) <= set(config.tickers):
                raise TradingError(
                    "Monitoring universe must include every owned position"
                )
            nonce = secrets.token_urlsafe(32)
            state.update(
                config=config.model_dump(mode="json"),
                authorized=False,
                epoch=state["epoch"] + 1,
                review_nonce=hashlib.sha256(nonce.encode()).hexdigest(),
                review_expires=(now + timedelta(minutes=5)).isoformat(),
                cycles=0,
                model_calls=0,
                cursor=(
                    config.replay_start.isoformat()
                    if config.replay_start
                    else None
                ),
            )
            state["portfolio"] = old or {
                "name": config.portfolio,
                "starting_capital": str(config.capital),
                "execution_mode": config.mode,
                "cash": str(config.capital),
                "positions": {},
                "realized_pnl": "0",
                "fees": "0",
                "day": now.date().isoformat(),
                "day_start_nav": str(config.capital),
            }
            if state["state"] != "READY":
                transition(
                    state,
                    State.READY,
                    "Configuration reviewed; not authorized",
                )
            self.store.log(
                connection,
                {
                    "event": "configuration",
                    "timestamp": now.isoformat(),
                    "config": state["config"],
                },
            )
            self.store.save(connection, state)
        return {
            "review_nonce": nonce,
            "configuration": config.model_dump(mode="json"),
            "state": "READY",
        }

    def start(self, nonce: str, confirmed: bool) -> Record:
        now = self.clock()
        with self.store.transaction() as connection:
            state = self.store.read(connection)
            if (
                state["state"] != "READY"
                or not confirmed
                or not secrets.compare_digest(
                    state.get("review_nonce", ""),
                    hashlib.sha256(nonce.encode()).hexdigest(),
                )
                or now >= datetime.fromisoformat(state["review_expires"])
            ):
                raise TradingError(
                    "Review the configuration and explicitly confirm within five minutes"
                )
            config = Config.model_validate(state["config"])
            if now >= config.expires_at:
                raise TradingError("Authorization expired")
            transition(
                state, State.RUNNING, "Explicitly authorized paper session"
            )
            state.update(
                authorized=True,
                epoch=state["epoch"] + 1,
                next_execution=now.isoformat(),
            )
            state.pop("review_nonce", None)
            state.pop("reduction_authorization", None)
            self.store.log(
                connection,
                {
                    "event": "start",
                    "timestamp": now.isoformat(),
                    "epoch": state["epoch"],
                },
            )
            self.store.save(connection, state)
        self._wake.set()
        return self.store.status()

    def control(
        self, command: str, reason: str = "User requested shutdown"
    ) -> Record:
        now = self.clock()
        with self.store.transaction() as connection:
            state = self.store.read(connection)
            if command == "kill":
                if state["state"] != "KILLED":
                    transition(state, State.KILLED, reason)
                state["kill"] = state["kill"] or {
                    "timestamp": now.isoformat(),
                    "reason": reason,
                }
            elif command == "pause":
                transition(state, State.PAUSED, "Paused by user")
            elif command == "resume":
                if state["state"] != "PAUSED":
                    raise TradingError("Only a paused session may resume")
                config = Config.model_validate(state["config"])
                if (
                    now >= config.expires_at
                    or state["cycles"] >= config.max_cycles
                    or state["inflight"]
                ):
                    raise TradingError(
                        "Expired, exhausted, or still completing a cancelled cycle; configure a new grant"
                    )
                transition(state, State.RUNNING, "Resumed by user")
            elif command == "stop":
                if state["state"] in {"RUNNING", "PAUSED"}:
                    transition(
                        state, State.STOPPING, "Revoking outstanding proposals"
                    )
                if state["state"] != "STOPPED":
                    transition(state, State.STOPPED, reason)
            elif command == "reset":
                if state["state"] != "KILLED":
                    raise TradingError(
                        "Reset applies only to a killed session"
                    )
                transition(
                    state,
                    State.DISABLED,
                    "Kill acknowledged; review and reauthorize before starting",
                )
                state.update(kill=None, config=None)
            else:
                raise TradingError("Unknown control command")
            state.update(
                authorized=command == "resume",
                epoch=state["epoch"] + 1,
                next_execution=(
                    now.isoformat() if command == "resume" else None
                ),
            )
            if command in {"kill", "stop", "reset", "pause"}:
                state.pop("reduction_authorization", None)
            # Fences pending proposals, including ones held by another process.
            self.store.log(
                connection,
                {
                    "event": command,
                    "timestamp": now.isoformat(),
                    "state": state["state"],
                    "reason": reason,
                },
            )
            self.store.save(connection, state)
        self._wake.set()
        return self.store.status()

    def _active(self, state: Record, config: Config, now: datetime) -> None:
        if (
            state["state"] != "RUNNING"
            or not state["authorized"]
            or state["kill"]
        ):
            raise TradingError("Execution authorization revoked")
        if now >= config.expires_at:
            raise TradingError("Session expired")
        if (
            now.weekday() not in config.weekdays
            or not config.session_start_utc
            <= now.time().replace(tzinfo=None)
            <= config.session_end_utc
        ):
            raise TradingError("Outside authorized UTC trading session")

    def reserve_call(self, epoch: int, cycle: str) -> None:
        with self.store.transaction() as connection:
            state = self.store.read(connection)
            config = Config.model_validate(state["config"])
            self._active(state, config, self.clock())
            if state["epoch"] != epoch or state["inflight"] != cycle:
                raise TradingError("Cancelled model request")
            if state["model_calls"] >= config.max_model_calls:
                raise TradingError("Model-call budget exhausted")
            state["model_calls"] += 1
            self.store.save(connection, state)

    def cycle(self) -> bool:
        """One bounded universe pass. No analysis occurs inside a write transaction."""
        if not self._cycle_lock.acquire(blocking=False):
            return False
        cycle = str(uuid4())
        proposal: Proposal | None = None
        epoch: int | None = None
        try:
            with self.store.transaction() as connection:
                state = self.store.read(connection)
                if state["state"] != "RUNNING" or state["inflight"]:
                    return False
                config = Config.model_validate(state["config"])
                now = self.clock()
                self._active(state, config, now)
                if state["cycles"] >= config.max_cycles:
                    raise TradingError("Cycle budget exhausted")
                if state["next_execution"] and now < datetime.fromisoformat(
                    state["next_execution"]
                ):
                    return False
                epoch = state["epoch"]
                state.update(inflight=cycle, cycles=state["cycles"] + 1)
                self.store.save(connection, state)
            for ticker in config.tickers:
                with self.store.transaction() as connection:
                    snapshot = self.store.read(connection)
                    self._active(snapshot, config, self.clock())
                    if snapshot["epoch"] != epoch:
                        raise TradingError("Cycle revoked")
                    cutoff = (
                        datetime.fromisoformat(snapshot["cursor"])
                        if config.mode == "historical"
                        else self.clock()
                    )
                    if config.mode == "historical" and (
                        config.replay_end is None or cutoff > config.replay_end
                    ):
                        raise TradingError("Historical replay complete")
                proposal = self.analyzer(
                    config,
                    ticker,
                    cutoff,
                    snapshot["portfolio"],
                    lambda: self.reserve_call(epoch, cycle),
                )
                self.submit(proposal, epoch, cycle)
            return True
        except Exception as error:
            # Worker boundary: fail closed. Store only exception class, not provider bodies/secrets.
            safe_reason = (
                str(error)
                if isinstance(error, TradingError)
                else type(error).__name__
            )
            with self.store.transaction() as connection:
                state = self.store.read(connection)
                owns_failure = (
                    epoch is None
                    and not state["inflight"]
                    or state["epoch"] == epoch
                    and state["inflight"] == cycle
                )
                if state["state"] == "RUNNING" and owns_failure:
                    transition(
                        state,
                        (
                            State.PAUSED
                            if isinstance(error, TradingError)
                            else State.ERROR
                        ),
                        safe_reason,
                    )
                    state.update(
                        authorized=False,
                        epoch=state["epoch"] + 1,
                        next_execution=None,
                    )
                self.store.log(
                    connection,
                    {
                        "event": "cycle_rejected",
                        "proposal": (
                            proposal.model_dump(mode="json")
                            if proposal
                            else None
                        ),
                        "timestamp": self.clock().isoformat(),
                        "reason": safe_reason,
                        "cycle": cycle,
                    },
                )
                self.store.save(connection, state)
            return False
        finally:
            with self.store.transaction() as connection:
                state = self.store.read(connection)
                if state["inflight"] == cycle:
                    state["inflight"] = None
                    state["last_execution"] = self.clock().isoformat()
                    if state["state"] == "RUNNING":
                        state["next_execution"] = (
                            self.clock()
                            + timedelta(seconds=config.interval_seconds)
                        ).isoformat()
                        if config.mode == "historical":
                            state["cursor"] = (
                                datetime.fromisoformat(state["cursor"])
                                + timedelta(days=1)
                            ).isoformat()
                        if state["cycles"] >= config.max_cycles:
                            transition(
                                state, State.PAUSED, "Cycle budget exhausted"
                            )
                            state.update(authorized=False, next_execution=None)
                    self.store.save(connection, state)
            self._cycle_lock.release()

    def submit(self, proposal: Proposal, epoch: int, cycle: str) -> Record:
        """Final authorization, risk checks, idempotency, fill and journal are atomic."""
        now = self.clock()
        with self.store.transaction() as connection:
            state = self.store.read(connection)
            config = Config.model_validate(state["config"])
            self._active(state, config, now)
            if state["epoch"] != epoch or state["inflight"] != cycle:
                raise TradingError("Stale or cancelled proposal")
            if proposal.ticker not in config.tickers:
                raise TradingError("Security not authorized")
            source_key = hashlib.sha256(
                encode(
                    [proposal.ticker, proposal.observed_at, proposal.action]
                ).encode()
            ).hexdigest()
            previous = connection.execute(
                "SELECT body FROM orders WHERE source_key=?", (source_key,)
            ).fetchone()
            if previous:
                self.store.log(
                    connection,
                    {
                        "event": "duplicate_prevented",
                        "timestamp": now.isoformat(),
                        "decision_reference": proposal.decision_reference,
                        "ticker": proposal.ticker,
                    },
                )
                return {
                    "status": "duplicate",
                    "order": __import__("json").loads(previous[0]),
                }
            reference_time = (
                proposal.cutoff if config.mode == "historical" else now
            )
            if (
                proposal.cutoff > now
                or proposal.available_at > proposal.cutoff
                or proposal.observed_at > proposal.cutoff
            ):
                raise TradingError("Future evidence is not eligible")
            if (
                not 0
                <= (reference_time - proposal.observed_at).total_seconds()
                <= config.max_data_age_seconds
            ):
                raise TradingError("Stale market observation")
            if not proposal.evidence_valid or not proposal.decision_valid:
                raise TradingError(
                    "Missing or invalid mandatory evidence or decision"
                )
            if not proposal.risk_passed:
                raise TradingError("Agent risk veto")
            portfolio = state["portfolio"]
            day = reference_time.date().isoformat()
            if portfolio["day"] != day:
                # Carry the last stored NAV into the new day BEFORE repricing, so
                # overnight losses cannot disappear into a reset baseline.
                portfolio.update(day=day, day_start_nav=str(nav(portfolio)))
                state["daily_trades"] = 0
            positions = portfolio["positions"]
            position = positions.get(proposal.ticker)
            if position:
                position.update(
                    mark=str(proposal.price),
                    mark_at=proposal.observed_at.isoformat(),
                )
            for held in positions.values():
                age = (
                    reference_time - datetime.fromisoformat(held["mark_at"])
                ).total_seconds()
                if not 0 <= age <= config.max_data_age_seconds:
                    raise TradingError(
                        "Stale portfolio valuation; order blocked"
                    )
            value = nav(portfolio)
            day_loss = (number(portfolio["day_start_nav"]) - value) / number(
                portfolio["day_start_nav"]
            )
            if value <= 0 or day_loss >= config.max_daily_loss:
                raise TradingError("Daily simulated loss limit reached")
            action, quantity = proposal.action, proposal.quantity
            if action in {"HOLD", "AVOID", "ABSTAIN"}:
                if quantity != 0:
                    raise TradingError(
                        "Non-order action must have zero quantity"
                    )
                if action == "HOLD" and not position:
                    raise TradingError("HOLD requires an owned position")
                result: Record = {
                    "status": "no_order",
                    "action": action,
                    "reason": proposal.reason,
                }
            else:
                if quantity <= 0 or (
                    action == "BUY" and quantity != config.quantity
                ):
                    raise TradingError(
                        "Quantity must match the user's deterministic order authorization"
                    )
                if action in {"TRIM", "SELL"}:
                    # Reduction quantities must be separately authorized, never model-invented.
                    approved = state.get("reduction_authorization", {})
                    if approved != {
                        "ticker": proposal.ticker,
                        "action": action,
                        "quantity": quantity,
                    }:
                        raise TradingError(
                            "No matching user-authorized reduction order"
                        )
                    if not position or quantity > position["quantity"]:
                        raise TradingError(
                            "Insufficient owned, available quantity"
                        )
                    if (
                        action == "SELL"
                        and quantity != position["quantity"]
                        or action == "TRIM"
                        and quantity >= position["quantity"]
                    ):
                        raise TradingError(
                            "SELL closes a position; TRIM must leave a positive position"
                        )
                if state["daily_trades"] >= config.max_daily_trades:
                    raise TradingError("Daily transaction limit reached")
                fill_price = proposal.price * (
                    1 + config.slippage
                    if action == "BUY"
                    else 1 - config.slippage
                )
                notional, cost = fill_price * quantity, config.fee
                if notional + cost > config.max_order:
                    raise TradingError("Maximum transaction amount exceeded")
                cash = number(portfolio["cash"])
                projected_nav = (
                    value - cost - abs(fill_price - proposal.price) * quantity
                )
                if (
                    number(portfolio["day_start_nav"]) - projected_nav
                ) / number(
                    portfolio["day_start_nav"]
                ) >= config.max_daily_loss:
                    raise TradingError(
                        "Projected daily simulated loss limit reached"
                    )
                if action == "BUY":
                    if cash < notional + cost:
                        raise TradingError("Insufficient cash")
                    old_quantity = position["quantity"] if position else 0
                    old_cost = (
                        number(position["average_cost"]) * old_quantity
                        if position
                        else Decimal(0)
                    )
                    new_quantity = old_quantity + quantity
                    future_nav = (
                        value - cost - (fill_price - proposal.price) * quantity
                    )
                    gross = value - cash + proposal.price * quantity
                    if (
                        future_nav <= 0
                        or proposal.price * new_quantity / future_nav
                        > config.max_position
                        or gross / future_nav > config.max_exposure
                    ):
                        raise TradingError(
                            "Position or total exposure limit exceeded"
                        )
                    if not position and len(positions) >= config.max_positions:
                        raise TradingError("Maximum open positions reached")
                    positions[proposal.ticker] = {
                        "quantity": new_quantity,
                        "average_cost": str(
                            (old_cost + notional + cost) / new_quantity
                        ),
                        "mark": str(proposal.price),
                        "mark_at": proposal.observed_at.isoformat(),
                    }
                    portfolio["cash"] = str(cash - notional - cost)
                else:
                    proceeds = notional - cost
                    if cash + proceeds < 0:
                        raise TradingError(
                            "Fees exceed available cash and proceeds"
                        )
                    portfolio["cash"] = str(cash + proceeds)
                    portfolio["realized_pnl"] = str(
                        number(portfolio["realized_pnl"])
                        + proceeds
                        - number(position["average_cost"]) * quantity
                    )
                    position["quantity"] -= quantity
                    if not position["quantity"]:
                        del positions[proposal.ticker]
                    state.pop("reduction_authorization", None)
                portfolio["fees"] = str(number(portfolio["fees"]) + cost)
                state["daily_trades"] += 1
                result = {
                    "id": str(uuid4()),
                    "timestamp": now.isoformat(),
                    "ticker": proposal.ticker,
                    "action": action,
                    "quantity": quantity,
                    "price": str(fill_price),
                    "fee": str(cost),
                    "slippage_cost": str(
                        abs(fill_price - proposal.price) * quantity
                    ),
                    "status": "FILLED",
                    "decision_reference": proposal.decision_reference,
                    "mode": config.mode,
                    "cycle": cycle,
                }
                connection.execute(
                    "INSERT INTO orders VALUES (?, ?, ?)",
                    (result["id"], source_key, encode(result)),
                )
            self.store.log(
                connection,
                {
                    "event": "decision",
                    "timestamp": now.isoformat(),
                    "cycle": cycle,
                    "proposal": proposal.model_dump(mode="json"),
                    "result": result,
                    "epoch": epoch,
                },
            )
            self.store.save(connection, state)
            return result

    def authorize_reduction(
        self, ticker: str, action: str, quantity: int
    ) -> Record:
        """One explicit order bound to an existing position; not an agent instruction."""
        with self.store.transaction() as connection:
            state = self.store.read(connection)
            if state["state"] != "PAUSED" or state["inflight"]:
                raise TradingError(
                    "Pause and wait for the active cycle before authorizing a reduction"
                )
            position = state["portfolio"]["positions"].get(ticker)
            if (
                action not in {"TRIM", "SELL"}
                or type(quantity) is not int
                or quantity <= 0
                or not position
                or quantity > position["quantity"]
            ):
                raise TradingError("Invalid owned reduction quantity")
            if (
                action == "SELL"
                and quantity != position["quantity"]
                or action == "TRIM"
                and quantity >= position["quantity"]
            ):
                raise TradingError(
                    "SELL must close; TRIM must leave an owned position"
                )
            state["reduction_authorization"] = {
                "ticker": ticker,
                "action": action,
                "quantity": quantity,
            }
            self.store.save(connection, state)
        return self.store.status()

    def start_worker(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self.recover()
        self._shutdown.clear()

        def run() -> None:
            while not self._shutdown.is_set():
                self._wake.wait(1)
                self._wake.clear()
                self.cycle()

        self._thread = Thread(
            target=run, name="stock-radar-paper", daemon=True
        )
        self._thread.start()

    def close(self) -> None:
        self._shutdown.set()
        self._wake.set()
        # Do not wait on an in-progress inference call before revoking execution.
        state = self.store.status()
        if state["state"] in {"RUNNING", "PAUSED"}:
            self.control("stop", "Backend shutdown; reauthorization required")
