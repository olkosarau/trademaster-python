"""HTTP-слой терминала: котировки и paper-торговля. Все маршруты требуют сессию пользователя."""
import asyncio
import time
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import Field

from . import engine, radar, service, storage
from .cabinet import principal
from .market import MarketError, market
from .models import Input, Money

router = APIRouter(prefix="/api/v1")
Symbol = Annotated[str, Field(pattern=r"^[A-Z0-9]{3,20}USDT$")]
ClientId = Annotated[str, Field(min_length=8, max_length=36, pattern=r"^[A-Za-z0-9_-]+$")]
Side = Literal["Buy", "Sell"]


class OrderIn(Input):
    client_order_id: ClientId
    symbol: Symbol
    side: Side
    qty: Money
    leverage: Annotated[int, Field(strict=True, ge=1, le=100)]
    stop_loss: Money | None = None
    take_profit: Money | None = None
    signal_id: UUID | None = None


class LimitIn(OrderIn):
    price: Money


class QtyIn(Input):
    qty: Money


class ProtectionIn(Input):
    stop_loss: Money
    take_profit: Money | None = None


def fail(exc):
    return HTTPException(exc.status, detail={"code": exc.code, "message": exc.message})


def no_price():
    return HTTPException(503, detail={"code": "PRICE_UNAVAILABLE", "message": "Нет свежей цены, повторите через секунду"})


async def instrument(symbol):
    try:
        rules = await market.rules(symbol)
    except MarketError:
        raise no_price() from None
    if rules is None:
        raise HTTPException(422, detail={"code": "INSTRUMENT_RULE", "message": "Инструмент не поддерживается"})
    return rules


async def run(fn):
    """Выполняет синхронную операцию движка в потоке; ошибки движка превращает в HTTP-ответ."""
    try:
        return await asyncio.to_thread(fn)
    except engine.TradeError as exc:
        raise fail(exc) from None


async def trade_context(uid, symbol=None):
    """Свежий снимок рынка по символу и последние цены по остальным открытым позициям."""
    try:
        rules = await instrument(symbol) if symbol else None
        snap = await market.snapshot(symbol) if symbol else None
        prices = await service.open_prices(uid)
    except MarketError:
        raise no_price() from None
    return rules, snap, prices


async def position_context(uid, trade_id):
    symbol = await asyncio.to_thread(_symbol_of, uid, trade_id)
    return (symbol, *(await trade_context(uid, symbol)))


def _symbol_of(uid, trade_id):
    with storage.connect() as conn:
        row = conn.execute("SELECT symbol FROM trades WHERE id=%s AND user_id=%s AND status='open'",
                           (trade_id, uid)).fetchone()
    if not row:
        raise engine.TradeError("NOT_FOUND", "Позиция не найдена или уже закрыта", 404)
    return row[0]


async def signal_ref(signal_id):
    if signal_id is None:
        return None

    def check():
        with storage.connect() as conn:
            return radar.exists(conn, signal_id)
    if not await asyncio.to_thread(check):
        raise HTTPException(422, detail={"code": "SIGNAL_NOT_FOUND", "message": "Сигнал не найден"})
    return str(signal_id)


# ---------- радар ----------

@router.get("/signals")
async def get_signals(user=Depends(principal)):
    def load():
        with storage.connect() as conn:
            return radar.list_active(conn, service.utcnow()), radar.stats(conn)
    active, stats = await asyncio.to_thread(load)
    return engine.public({"signals": active, "stats": stats})


# ---------- котировки ----------

@router.get("/market/symbols")
async def symbols(user=Depends(principal)):
    try:
        cat = await market.catalog()
    except MarketError:
        raise no_price() from None
    keys = ("symbol", "base", "tick", "step", "min_qty", "min_notional")
    return {"source": cat["source"], "list": [engine.public({k: r[k] for k in keys}) for r in cat["list"][:400]]}


@router.get("/market/snapshot")
async def snapshot(symbol: Symbol = Query(), user=Depends(principal)):
    started = time.monotonic()
    try:
        s = await market.snapshot(symbol)
    except MarketError:
        raise no_price() from None
    return engine.public({**s, "bids": s["bids"][:14], "asks": s["asks"][:14],
                          "ping": round((time.monotonic() - started) * 1000)})


@router.get("/market/candles")
async def candles(symbol: Symbol = Query(), interval: Literal["1m", "5m", "15m", "1h", "4h"] = "15m",
                  user=Depends(principal)):
    try:
        return engine.public(await market.candles(symbol, interval, 120))
    except MarketError:
        raise no_price() from None


# ---------- торговля ----------

@router.get("/trade/state")
async def get_state(user=Depends(principal)):
    uid = user[0]
    try:
        prices = await service.open_prices(uid)
    except MarketError:
        raise no_price() from None
    return engine.public(await run(lambda: _state(uid, prices)))


def _state(uid, prices):
    with storage.connect() as conn:
        return engine.state(conn, uid, prices)


@router.post("/trade/orders")
async def new_order(body: OrderIn, user=Depends(principal)):
    uid = user[0]
    rules, snap, prices = await trade_context(uid, body.symbol)
    params = body.model_dump()
    params["signal_id"] = await signal_ref(body.signal_id)
    params["entry_reason"] = "ai_signal" if params["signal_id"] else "manual"
    now = service.utcnow()

    def op():
        with storage.connect() as conn:
            return engine.place_market(conn, uid, params, snap, rules, prices, now)
    trade_id, duplicate = await run(op)
    return {"id": trade_id, "duplicate": duplicate}


@router.post("/trade/limit-orders")
async def new_limit(body: LimitIn, user=Depends(principal)):
    uid = user[0]
    rules, snap, prices = await trade_context(uid, body.symbol)
    params = body.model_dump()
    params["signal_id"] = None
    now = service.utcnow()

    def op():
        with storage.connect() as conn:
            return engine.place_limit(conn, uid, params, snap, rules, prices, now)
    order_id, duplicate = await run(op)
    return {"id": order_id, "duplicate": duplicate}


@router.delete("/trade/limit-orders/{order_id}")
async def drop_limit(order_id: int, user=Depends(principal)):
    def op():
        with storage.connect() as conn:
            engine.cancel_limit(conn, user[0], order_id)
    await run(op)
    return {"ok": True}


@router.post("/trade/positions/{trade_id}/close")
async def close(trade_id: int, user=Depends(principal)):
    uid = user[0]
    try:
        symbol = await asyncio.to_thread(_symbol_of, uid, trade_id)
    except engine.TradeError as exc:
        raise fail(exc) from None
    _, snap, _ = await trade_context(uid, symbol)
    now = service.utcnow()

    def op():
        with storage.connect() as conn:
            return engine.close_position(conn, uid, trade_id, snap, now)
    return engine.public(await run(op))


@router.post("/trade/positions/{trade_id}/partial")
async def partial(trade_id: int, body: QtyIn, user=Depends(principal)):
    uid = user[0]
    try:
        symbol, rules, snap, _ = await position_context(uid, trade_id)
    except engine.TradeError as exc:
        raise fail(exc) from None
    now = service.utcnow()

    def op():
        with storage.connect() as conn:
            return engine.partial_close(conn, uid, trade_id, body.qty, snap, rules, now)
    return engine.public(await run(op))


@router.post("/trade/positions/{trade_id}/add")
async def add(trade_id: int, body: QtyIn, user=Depends(principal)):
    uid = user[0]
    try:
        symbol, rules, snap, prices = await position_context(uid, trade_id)
    except engine.TradeError as exc:
        raise fail(exc) from None
    now = service.utcnow()

    def op():
        with storage.connect() as conn:
            return engine.add_to_position(conn, uid, trade_id, body.qty, snap, rules, prices, now)
    return engine.public(await run(op))


@router.put("/trade/positions/{trade_id}/protection")
async def protection(trade_id: int, body: ProtectionIn, user=Depends(principal)):
    uid = user[0]
    try:
        symbol, rules, snap, _ = await position_context(uid, trade_id)
    except engine.TradeError as exc:
        raise fail(exc) from None
    now = service.utcnow()

    def op():
        with storage.connect() as conn:
            return engine.update_protection(conn, uid, trade_id, body.stop_loss, body.take_profit, snap, rules, now)
    return engine.public(await run(op))


@router.post("/trade/reset")
async def reset(user=Depends(principal)):
    now = service.utcnow()

    def op():
        with storage.connect() as conn:
            return engine.reset(conn, user[0], now)
    return engine.public(await run(op))
