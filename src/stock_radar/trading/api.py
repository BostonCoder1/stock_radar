"""Authenticated, local single-owner controls. No public autonomous endpoint."""

from __future__ import annotations

from functools import lru_cache
from ipaddress import IPv6Address, ip_address
import os
from pathlib import Path
import secrets
from threading import Lock
from typing import Callable, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .analysis import ResearchAnalyzer
from .contracts import Config, Record
from .controller import Controller, nav, number
from .store import Store, TradingError, control_token

ROOT = Path(__file__).resolve().parents[3]
_service_lock = Lock()
LOCAL_DEVELOPMENT_TOKEN = "agentictrade"
LOCAL_ORIGINS = {"http://localhost:3000", "http://127.0.0.1:3000"}


def _local_request(request: Request, origin: str | None) -> bool:
    """The development alias is limited to local clients, including the proxy."""
    if not request.client or origin and origin not in LOCAL_ORIGINS:
        return False
    addresses = [request.client.host]
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        addresses.extend(value.strip() for value in forwarded.split(","))
    try:
        for address in addresses:
            parsed = ip_address(address)
            if isinstance(parsed, IPv6Address) and parsed.ipv4_mapped:
                parsed = parsed.ipv4_mapped
            if not parsed.is_loopback:
                return False
        return True
    except ValueError:
        return False


@lru_cache(maxsize=1)
def service() -> tuple[Controller, str]:
    directory = Path(
        os.environ.get(
            "STOCK_RADAR_TRADING_DIR", str(ROOT / ".local-only/trading")
        )
    )
    token = control_token(directory)
    database = Path(
        os.environ.get(
            "STOCK_RADAR_DATABASE", str(ROOT / "data/stock_radar.sqlite")
        )
    )
    controller = Controller(
        Store(directory / "paper.sqlite"), ResearchAnalyzer(database)
    )
    controller.start_worker()
    return controller, token


def authenticated(
    request: Request,
    authorization: str | None = Header(default=None),
    origin: str | None = Header(default=None),
) -> Controller:
    # Headers are never logged. The bearer is a local file capability, unrelated to provider credentials.
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Local paper-trading control token required")
    allowed = set(LOCAL_ORIGINS)
    allowed.update(
        filter(
            None, os.environ.get("STOCK_RADAR_TRADING_ORIGINS", "").split(",")
        )
    )
    if origin and origin not in allowed:
        raise HTTPException(403, "Trading control origin is not authorized")
    with _service_lock:
        controller, token = service()
    supplied = authorization[7:]
    development_access = secrets.compare_digest(
        supplied, LOCAL_DEVELOPMENT_TOKEN
    ) and _local_request(request, origin)
    if not secrets.compare_digest(supplied, token) and not development_access:
        raise HTTPException(403, "Invalid paper-trading control token")
    return controller


class Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    review_nonce: str = Field(min_length=1, max_length=200)
    confirmed: bool = Field(strict=True)


class Reason(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(
        default="User requested emergency shutdown",
        min_length=1,
        max_length=200,
        pattern=r"^[^\r\n]+$",
    )


class Reduction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ticker: str = Field(pattern=r"^[A-Z]{1,5}$")
    action: Literal["TRIM", "SELL"]
    quantity: int = Field(gt=0, strict=True)


def create_router() -> APIRouter:
    router = APIRouter(prefix="/v1/trading", tags=["Local paper trading"])

    def invoke(operation: Callable[[], Record]) -> Record:
        try:
            return operation()
        except TradingError as error:
            raise HTTPException(409, str(error)) from error

    @router.get("/status")
    def status(controller: Controller = Depends(authenticated)) -> Record:
        state = controller.store.status()
        # The five-minute review capability is never part of polling responses.
        state.pop("review_expires", None)
        return state

    @router.get("/config")
    def config(controller: Controller = Depends(authenticated)) -> Record:
        return {
            "config": controller.store.status()["config"],
            "supported_policies": ["historical-research-v1"],
            "limitations": [
                "Certified research-v1 portfolio decisions are not yet adapted to the autonomous bot. Existing E1–E4 experiments remain separate.",
                "Historical workflow supports BUY/HOLD/AVOID/ABSTAIN. Reduction gateway requires separate exact user authorization and a compatible validated proposal.",
            ],
        }

    @router.put("/config")
    def configure(
        settings: Config, controller: Controller = Depends(authenticated)
    ) -> Record:
        return invoke(lambda: controller.configure(settings))

    @router.post("/start")
    def start(
        body: Confirmation, controller: Controller = Depends(authenticated)
    ) -> Record:
        return invoke(
            lambda: controller.start(body.review_nonce, body.confirmed)
        )

    @router.post("/pause")
    def pause(controller: Controller = Depends(authenticated)) -> Record:
        return invoke(lambda: controller.control("pause"))

    @router.post("/resume")
    def resume(controller: Controller = Depends(authenticated)) -> Record:
        return invoke(lambda: controller.control("resume"))

    @router.post("/stop")
    def stop(controller: Controller = Depends(authenticated)) -> Record:
        return invoke(lambda: controller.control("stop"))

    @router.post("/kill")
    def kill(
        body: Reason, controller: Controller = Depends(authenticated)
    ) -> Record:
        return invoke(lambda: controller.control("kill", body.reason))

    @router.post("/reset")
    def reset(controller: Controller = Depends(authenticated)) -> Record:
        return invoke(lambda: controller.control("reset"))

    @router.post("/reduction-authorization")
    def reduction(
        body: Reduction, controller: Controller = Depends(authenticated)
    ) -> Record:
        return invoke(
            lambda: controller.authorize_reduction(
                body.ticker, body.action, body.quantity
            )
        )

    @router.get("/portfolio")
    def portfolio(controller: Controller = Depends(authenticated)) -> Record:
        state = controller.store.status()
        book = state["portfolio"]
        if not book:
            return {"portfolio": None}
        value = nav(book)
        unrealized = sum(
            (number(p["mark"]) - number(p["average_cost"])) * p["quantity"]
            for p in book["positions"].values()
        )
        return {
            "portfolio": book,
            "value": str(value),
            "unrealized_pnl": str(unrealized),
            "daily_pnl": str(value - number(book["day_start_nav"])),
            "exposure": (
                str((value - number(book["cash"])) / value)
                if value > 0
                else None
            ),
            "valuation": "Last stored marks; not a live quote or guaranteed executable market price",
        }

    @router.get("/orders")
    def orders(controller: Controller = Depends(authenticated)) -> Record:
        return {
            "orders": controller.store.rows("orders"),
            "pending_orders": [],
            "execution": "Immediate atomic paper fills only; no external or queued orders",
        }

    @router.get("/activity")
    def activity(controller: Controller = Depends(authenticated)) -> Record:
        return {"activity": controller.store.rows("activity")}

    @router.get("/risk")
    def risk(controller: Controller = Depends(authenticated)) -> Record:
        state = controller.store.status()
        return {
            "state": state["state"],
            "authorized": state["authorized"],
            "reason": state["reason"],
            "limits": state["config"],
            "daily_trades": state["daily_trades"],
            "model_calls": state["model_calls"],
            "cycles": state["cycles"],
            "kill": state["kill"],
        }

    @router.on_event("shutdown")
    def shutdown() -> None:
        if service.cache_info().currsize:
            service()[0].close()

    return router
