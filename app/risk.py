"""Paper-order preflight. All prices are caller-supplied scenario inputs."""
from dataclasses import dataclass
from decimal import Decimal as D, ROUND_FLOOR, ROUND_HALF_UP, localcontext
from typing import Literal

Side = Literal["Buy", "Sell"]


@dataclass(frozen=True)
class Order:
    side: Side
    entry: D
    qty: D
    stop: D | None
    target: D | None
    leverage: int


@dataclass(frozen=True)
class Rules:
    tick: D
    step: D
    min_qty: D
    min_notional: D
    mmr: D


@dataclass(frozen=True)
class Portfolio:
    equity: D
    available: D
    open_risk: D
    open_positions: int


def round_tick(price: D, tick: D) -> D:
    return (price / tick).to_integral_value(rounding=ROUND_HALF_UP) * tick


def size_from_risk(equity: D, pct: D, entry: D, stop: D, step: D) -> D:
    if min(equity, pct, entry, stop, step) <= 0 or entry == stop:
        return D(0)
    with localcontext() as ctx:
        ctx.prec = 80
        lots = equity * pct / (100 * abs(entry - stop) * step)
        return lots.to_integral_value(rounding=ROUND_FLOOR) * step


def liquidation_price(order: Order, mmr: D) -> D:
    distance = order.entry * (D(1) / order.leverage - mmr)
    return order.entry - distance if order.side == "Buy" else order.entry + distance


def rejection(order: Order, rules: Rules, portfolio: Portfolio) -> str | None:
    with localcontext() as ctx:
        ctx.prec = 80
        return _check(order, rules, portfolio)


def _check(o: Order, r: Rules, p: Portfolio) -> str | None:
    if o.entry <= 0:
        return "PRICE_UNAVAILABLE"
    if min(r.tick, r.step, r.min_qty, r.min_notional) <= 0 or not 0 <= r.mmr < 1:
        return "INSTRUMENT_RULE"
    if o.qty < r.min_qty or o.qty * o.entry < r.min_notional or o.qty % r.step:
        return "INSTRUMENT_RULE"
    if o.stop is None or o.stop <= 0:
        return "SL_REQUIRED"
    if any(price % r.tick for price in (o.entry, o.stop, o.target) if price is not None):
        return "INSTRUMENT_RULE"
    sign = 1 if o.side == "Buy" else -1
    distance = sign * (o.entry - o.stop)
    if distance <= 0:
        return "SL_INVALID"
    if o.target is not None:
        reward = sign * (o.target - o.entry)
        if o.target <= 0 or reward <= 0:
            return "TP_INVALID"
        if reward < D("1.5") * distance:
            return "RR_TOO_LOW"
    if not 1 <= o.leverage <= 10:
        return "LEVERAGE_TOO_HIGH"
    risk = distance * o.qty
    if risk > p.equity * D(".02"):
        return "RISK_TOO_HIGH"
    if risk + p.open_risk > p.equity * D(".06"):
        return "TOTAL_RISK_TOO_HIGH"
    if o.qty * o.entry > p.available * o.leverage:
        return "INSUFFICIENT_MARGIN"
    if r.mmr * o.leverage >= 1 or distance > D(".8") * abs(o.entry - liquidation_price(o, r.mmr)):
        return "SL_BEYOND_LIQUIDATION"
    if p.open_positions >= 3:
        return "MAX_POSITIONS"
    return None
