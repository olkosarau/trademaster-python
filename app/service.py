"""Связка рынка и движка: подтягивает данные с бирж и применяет их в одной транзакции на пользователя."""
import asyncio
import logging
from datetime import datetime, timezone

from . import engine, storage
from .market import MarketError, market

log = logging.getLogger("trademaster.service")
MAX_CANDLES = 1000


def utcnow():
    return datetime.now(timezone.utc)


def _open_symbols(uid):
    with storage.connect() as conn:
        return [r[0] for r in conn.execute(
            "SELECT DISTINCT symbol FROM trades WHERE user_id=%s AND status='open'", (uid,)).fetchall()]


def _needs(uid):
    with storage.connect() as conn:
        return engine.needed_symbols(conn, uid)


def active_user_ids():
    with storage.connect() as conn:
        rows = conn.execute("""SELECT user_id FROM trades WHERE status='open'
            UNION SELECT user_id FROM limit_orders WHERE status='pending'
            UNION SELECT user_id FROM bot_instances WHERE mode='paper' AND status IN ('running','paused')""").fetchall()
    return [r[0] for r in rows]


async def last_prices(symbols):
    """Последние цены по символам. Нет свежей цены хотя бы по одному — MarketError."""
    symbols = sorted(set(symbols))
    snaps = await asyncio.gather(*(market.snapshot(s) for s in symbols))
    return {s: snap["last"] for s, snap in zip(symbols, snaps)}


async def open_prices(uid, extra=()):
    symbols = await asyncio.to_thread(_open_symbols, uid)
    return await last_prices([*symbols, *extra])


async def sync_user(uid):
    """Закрывает позиции по SL/TP/ликвидации и исполняет лимитные заявки по минутным свечам."""
    needs = await asyncio.to_thread(_needs, uid)
    if not needs:
        return {"closed": [], "filled": []}
    now = utcnow()
    candles, rules = {}, {}
    market_ok = True
    for sym, since_ms in needs.items():
        minutes = (engine.now_ms(now) - since_ms) // 60_000 + 3
        if minutes > MAX_CANDLES:
            log.warning("user %s %s: gap %s min exceeds %s candles", uid, sym, minutes, MAX_CANDLES)
        try:
            candles[sym] = await market.candles(sym, "1m", min(max(minutes, 5), MAX_CANDLES))
            rules[sym] = await market.rules(sym)
            if not candles[sym] or engine.now_ms(now) - candles[sym][-1]["t"] > 120_000:
                market_ok = False
        except MarketError:
            market_ok = False
            continue  # символ недоступен сейчас — повторим на следующем тике
    symbols = await asyncio.to_thread(_open_symbols, uid)
    prices = await last_prices(symbols) if symbols else {}

    def run():
        with storage.connect() as conn:
            closed = engine.sync_exits(conn, uid, candles, now)
            still = {s: p for s, p in prices.items()}
            filled = engine.sync_limits(conn, uid, candles, rules, still, now)
        return {"closed": closed, "filled": filled, "market_ok": market_ok}
    return await asyncio.to_thread(run)
