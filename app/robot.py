"""Transactional paper robot. Only the worker calls evaluate()."""

import asyncio
import json
import os
from datetime import timedelta
from decimal import Decimal as D

from . import engine, radar, service, storage
from .market import MarketError, market
from .orderbook import fill_market

DEFAULTS = dict(
    risk_pct=0.5,
    total_pct=3,
    positions=2,
    leverage=3,
    daily_trades=6,
    daily_loss_pct=2,
    losses=4,
    drawdown_pct=8,
)
COLS = (
    "id,user_id,status,control,limits,peak_equity,day_utc,day_equity,heartbeat,"
    "halt_reason,streak_since,account_cycle,updated_at,mode,account_id,exchange_key"
).split(",")
TTL = timedelta(minutes=5)
GAP = timedelta(seconds=90)
# Биржевой робот ходит в Bybit с таймаутами и повторами, поэтому ему даётся больше времени на тик.
EXCHANGE_GAP = timedelta(seconds=max(90, int(os.getenv("EXCHANGE_HEARTBEAT_GAP", "300"))))


def read(conn, uid, mode="paper"):
    row = conn.execute(
        f"SELECT {','.join(COLS)} FROM bot_instances WHERE user_id=%s AND mode=%s",
        (uid,mode),
    ).fetchone()
    return dict(zip(COLS, row)) if row else None


def init(conn, uid, acc, mode="paper"):
    conn.execute(
        """INSERT INTO bot_instances(user_id,account_id,mode,strategy_id,params,limits)
        SELECT %s,%s,%s,id,'{}',%s FROM strategies WHERE code='paper_radar_v1'
        ON CONFLICT DO NOTHING""",
        (uid, acc["id"], mode, json.dumps(DEFAULTS)),
    )
    return read(conn, uid, mode)


def transition(conn, bot, status, reason, now):
    conn.execute(
        """UPDATE bot_instances SET status=%s,halt_reason=%s,updated_at=%s WHERE id=%s""",
        (status, reason, now, bot["id"]),
    )
    conn.execute(
        """UPDATE bot_decisions SET status='blocked',reason=%s,decided_at=%s
        WHERE bot_id=%s AND status IN ('proposed','confirmed')
        AND NOT EXISTS (SELECT 1 FROM exchange_entries e WHERE e.decision_id=bot_decisions.id AND e.state IN ('sending','accepted'))""",
        (reason, now, bot["id"]),
    )
    kind = {
        "running": "started",
        "halted": "halted",
        "paused": "paused",
        "stopped": "stopped",
    }[status]
    conn.execute(
        "INSERT INTO bot_events(bot_id,kind,details) VALUES (%s,%s,%s)",
        (bot["id"], kind, json.dumps({"reason": reason})),
    )


def todo(conn, bot, now):
    pending = conn.execute(
        """SELECT id,status,scenario,expires_at FROM bot_decisions
        WHERE bot_id=%s AND status IN ('confirmed','proposed') ORDER BY id LIMIT 1""",
        (bot["id"],),
    ).fetchone()
    if pending:
        return pending
    for sig in radar.list_active(conn, now):
        key = f"{bot['id']}:{sig['id']}"
        if not conn.execute(
            "SELECT 1 FROM bot_decisions WHERE decision_key=%s", (key,)
        ).fetchone():
            return None, "new", sig, min(now + TTL, sig["expires_at"])
    return None, "idle", {}, now


def prepare(uid):
    with storage.connect() as conn:
        bot = read(conn, uid)
        if not bot or bot["status"] not in ("running", "paused"):
            return None
        item = todo(conn, bot, service.utcnow())
        symbols = {t["symbol"] for t in engine.open_trades(conn, uid)}
        symbols.add(item[2].get("symbol", "BTCUSDT"))
        return bot["updated_at"], symbols, item[2].get("symbol")


def safety(conn, bot, acc, equity, now):
    conn.execute("""INSERT INTO equity_samples(bot_id,bucket,equity) VALUES(%s,date_trunc('minute',%s::timestamptz),%s)
                 ON CONFLICT(bot_id,bucket) DO UPDATE SET equity=excluded.equity""",(bot["id"],now,equity))
    limits = bot["limits"]
    new_day = bot["day_utc"] != now.date()
    base = equity if new_day or bot["day_equity"] is None else bot["day_equity"]
    peak = max(bot["peak_equity"] or equity, equity)
    conn.execute(
        """UPDATE bot_instances SET heartbeat=%s,day_utc=%s,day_equity=%s,peak_equity=%s,
                 account_cycle=%s WHERE id=%s""",
        (now, now.date(), base, peak, acc["cycle"], bot["id"]),
    )
    if bot["account_cycle"] not in (None, acc["cycle"]):
        return "halted", "Учебный счёт сброшен"
    gap = GAP if bot.get("mode", "paper") == "paper" else EXCHANGE_GAP
    if bot["status"] == "running" and bot["heartbeat"] and now - bot["heartbeat"] > gap:
        return "halted", "Потеря связи с воркером"
    if equity <= 0 or equity <= peak * (1 - D(str(limits["drawdown_pct"])) / 100):
        return "halted", "Максимальная просадка"
    if bot["status"] == "paused" and bot["halt_reason"] == "Серия убытков":
        return "paused", "Серия убытков"
    if equity <= base * (1 - D(str(limits["daily_loss_pct"])) / 100):
        return "paused", "Дневной убыток"
    if bot.get("mode","paper") == "paper":
        recent = conn.execute(
            """SELECT pnl_gross-fee_total FROM trades WHERE account_id=%s AND cycle=%s
            AND managed_by='bot' AND closed_at >= COALESCE(%s,'-infinity'::timestamptz)
            ORDER BY closed_at DESC,id DESC LIMIT %s""",
            (acc["id"], acc["cycle"], bot["streak_since"], limits["losses"]),
        ).fetchall()
    else:
        recent = conn.execute("""SELECT net_pnl FROM exchange_entries WHERE bot_id=%s AND state='closed'
            AND closed_at >= COALESCE(%s,'-infinity'::timestamptz)
            ORDER BY closed_at DESC,decision_id DESC LIMIT %s""",
            (bot["id"],bot["streak_since"],limits["losses"])).fetchall()
    if len(recent) == limits["losses"] and all(n[0] < 0 for n in recent):
        return "paused", "Серия убытков"
    return None


def order_plan(sig, limits, pf, pending, rules, snap, fixed=None):
    """Use executable book prices, include round-trip fees and committed limit orders."""
    equity = pf["equity"]
    reserved = sum(o["price"] * o["qty"] / o["leverage"] for o in pending)
    risk = pf["open_risk"] + sum(
        abs(o["price"] - o["stop_loss"]) * o["qty"] for o in pending
    )
    if len(pf["rows"]) + len(pending) >= limits["positions"]:
        raise engine.TradeError("MAX_POSITIONS", "Достигнут лимит позиций и заявок")
    if any(t["symbol"] == sig["symbol"] for t in [*pf["rows"], *pending]):
        raise engine.TradeError(
            "POSITION_EXISTS", "По паре уже есть позиция или заявка"
        )
    budget = min(
        equity * D(str(limits["risk_pct"])) / 100,
        equity * D(str(limits["total_pct"])) / 100 - risk,
    )
    side = "Buy" if sig["direction"] == "long" else "Sell"
    levels = snap["asks"] if side == "Buy" else snap["bids"]
    sl, tp = D(sig["stop_loss"]), D(sig["take_profit"])
    available = pf["available"] - reserved
    if fixed is None:
        # Walk the book with both budgets before rounding to the instrument lot.
        remaining_risk, remaining_margin = budget, available
        quantity = D(0)
        for price, size in levels:
            if price <= 0 or size <= 0:
                raise engine.TradeError("PRICE_UNAVAILABLE")
            unit_risk = abs(price - sl) + (price + sl) * engine.TAKER
            unit_margin = price / limits["leverage"] + price * engine.TAKER
            take = min(size, remaining_risk / unit_risk, remaining_margin / unit_margin)
            quantity += take
            if take < size:
                break
            remaining_risk -= take * unit_risk
            remaining_margin -= take * unit_margin
        qty = engine.floor_step(quantity, rules["step"])
    else:
        qty = D(fixed)
    if qty <= 0:
        raise engine.TradeError(
            "RISK_TOO_HIGH", "Недостаточно свободного риска или маржи"
        )
    try:
        avg, _ = fill_market(levels, qty)
    except ValueError:
        raise engine.TradeError(
            "INSUFFICIENT_LIQUIDITY", "Недостаточно глубины стакана"
        ) from None
    if not D(sig["entry_low"]) <= avg <= D(sig["entry_high"]):
        raise engine.TradeError(
            "ENTRY_RANGE", "Цена исполнения вышла из диапазона сигнала"
        )
    if (
        qty * (abs(avg - sl) + (avg + sl) * engine.TAKER) > budget
        or qty * avg * (1 / D(limits["leverage"]) + engine.TAKER) > available
    ):
        raise engine.TradeError(
            "RISK_TOO_HIGH", "После учёта стакана превышен риск или доступная маржа"
        )
    sign = 1 if side == "Buy" else -1
    distance = sign * (avg - sl)
    if distance <= 0 or sign * (tp - avg) < D("1.5") * distance:
        raise engine.TradeError("RR_TOO_LOW")
    engine.check(
        engine.rules_of(rules),
        side,
        qty,
        avg,
        sl,
        tp,
        limits["leverage"],
        pf,
        len(pf["rows"]),
    )
    return dict(
        symbol=sig["symbol"],
        side=side,
        qty=qty,
        leverage=limits["leverage"],
        stop_loss=sl,
        take_profit=tp,
    )


def evaluate(uid, revision, snaps, symbol, rules, problem=None):
    with storage.connect() as conn:
        acc = engine.lock_account(conn, uid)
        bot = read(conn, uid)
        now = service.utcnow()
        if (
            not bot
            or bot["updated_at"] != revision
            or bot["status"] not in ("running", "paused")
        ):
            return
        if problem:
            transition(conn, bot, "halted", problem, now)
            return
        if bot["heartbeat"] and timedelta(0) <= now - bot["heartbeat"] < timedelta(
            seconds=2
        ):
            return
        prices = {s: v["last"] for s, v in snaps.items()}
        trades = engine.open_trades(conn, uid)
        if any(t["symbol"] not in prices for t in trades):
            return  # portfolio changed during fetch; retry with a complete snapshot
        if any(
            abs(engine.now_ms(now) - v["ts"]) > engine.MAX_PRICE_AGE_MS
            for v in snaps.values()
        ):
            transition(conn, bot, "halted", "Устаревшие котировки Bybit", now)
            return
        pf = engine.portfolio(acc["balance"], trades, prices)
        limit = safety(conn, bot, acc, pf["equity"], now)
        if limit:
            if bot["status"] != limit[0] or bot["halt_reason"] != limit[1]:
                transition(conn, bot, *limit, now)
            return
        if bot["status"] == "paused":
            if bot["halt_reason"] != "Дневной убыток" or bot["day_utc"] == now.date():
                return
            transition(conn, bot, "running", "Начались новые сутки UTC", now)
        did, state, sig, expires = todo(conn, bot, now)
        if state == "idle":
            # Coalesce repeated identical idle decisions within a minute.
            key = f"idle:{bot['id']}:{int(now.timestamp()) // 60}"
            conn.execute(
                """INSERT INTO bot_decisions(bot_id,symbol,decision,status,features,reason,decision_key)
                VALUES (%s,'—','skip','blocked','{}','Нет нового сигнала',%s) ON CONFLICT DO NOTHING""",
                (bot["id"], key),
            )
            return
        if did and now >= expires:
            conn.execute(
                "UPDATE bot_decisions SET status='expired',reason='Истёк срок',decided_at=%s WHERE id=%s",
                (now, did),
            )
            return
        if sig["symbol"] != symbol:
            return
        if state == "proposed":
            return
        if not did:
            scenario = {
                k: sig[k]
                for k in (
                    "id",
                    "symbol",
                    "direction",
                    "entry_low",
                    "entry_high",
                    "stop_loss",
                    "take_profit",
                    "score",
                )
            }
            did = conn.execute(
                """INSERT INTO bot_decisions(bot_id,symbol,decision,status,features,scenario,reason,
                decision_key,expires_at) VALUES (%s,%s,'open','confirmed','{}',%s,'Сигнал радара',%s,%s) RETURNING id""",
                (
                    bot["id"],
                    symbol,
                    json.dumps(engine.public(scenario)),
                    f"{bot['id']}:{sig['id']}",
                    expires,
                ),
            ).fetchone()[0]
        try:
            active = conn.execute(
                """SELECT 1 FROM ai_signals WHERE id=%s AND status='active' AND expires_at>%s
                                     FOR SHARE""",
                (sig["id"], now),
            ).fetchone()
            if not active:
                raise engine.TradeError("INACTIVE", "Сигнал уже закрыт")
            n = conn.execute(
                """SELECT count(*) FROM trades WHERE account_id=%s AND managed_by='bot'
                AND opened_at >= %s""",
                (acc["id"], now.replace(hour=0, minute=0, second=0, microsecond=0)),
            ).fetchone()[0]
            if n >= bot["limits"]["daily_trades"]:
                raise engine.TradeError(
                    "DAILY_COUNT", "Достигнут лимит сделок за сутки UTC"
                )
            order = order_plan(
                sig,
                bot["limits"],
                pf,
                engine.pending_limits(conn, uid),
                rules,
                snaps[symbol],
                sig.get("qty"),
            )
            if state == "new" and bot["control"] == "auto_confirm":
                scenario.update(qty=str(order["qty"]), leverage=order["leverage"])
                conn.execute(
                    "UPDATE bot_decisions SET status='proposed',scenario=%s,reason='Ожидает решения' WHERE id=%s",
                    (json.dumps(engine.public(scenario)), did),
                )
                return
            conn.execute("UPDATE bot_decisions SET reference_price=%s WHERE id=%s",((snaps[symbol]["asks"][0][0]+snaps[symbol]["bids"][0][0])/2,did))
            order.update(
                client_order_id=f"robot-{bot['id']}-{did}",
                signal_id=sig["id"],
                entry_reason="bot",
                managed_by="bot",
            )
            tid, dup = engine.place_market(
                conn, uid, order, snaps[symbol], rules, prices, now
            )
            if dup:
                raise engine.TradeError(
                    "ORDER_ID_COLLISION", "Идентификатор заявки уже занят"
                )
            conn.execute(
                "UPDATE bot_decisions SET status='executed',trade_id=%s,reason='Открыта позиция',decided_at=%s WHERE id=%s",
                (tid, now, did),
            )
        except engine.TradeError as exc:
            conn.execute(
                "UPDATE bot_decisions SET status='blocked',reason=%s,decided_at=%s WHERE id=%s",
                (exc.message, now, did),
            )


async def tick_user(uid):
    task = await asyncio.to_thread(prepare, uid)
    if not task:
        return
    revision, symbols, symbol = task
    try:
        rules = await market.rules(symbol) if symbol else None
        if symbol and not rules:
            raise MarketError("missing rules")
        quotes = await asyncio.gather(*(market.snapshot(s) for s in sorted(symbols)))
    except MarketError:
        await asyncio.to_thread(
            evaluate, uid, revision, {}, symbol, None, "Нет свежих данных Bybit"
        )
        return
    await asyncio.to_thread(
        evaluate, uid, revision, dict(zip(sorted(symbols), quotes)), symbol, rules
    )
