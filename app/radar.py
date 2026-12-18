"""Радар: фоновый поиск сценариев по самым ликвидным парам, хранение сигналов и учёт их исходов.

Правила:
* Сигнал неизменяем после создания: уровни не пересчитываются, иначе исход нельзя честно измерить.
* По символу одновременно один активный сигнал.
* Исход — теоретический: проигрываются минутные свечи от момента создания до касания SL или TP
  (при одновременном касании первым считается стоп) либо до истечения срока (4 часа).
  Это не прогноз и не обещание результата, а честная статистика самого скринера.
"""
import asyncio
import json
import logging
import uuid
from datetime import timedelta
from decimal import Decimal as D

from . import engine, signals, storage
from .engine import dec, from_ms, now_ms, r8, to_ms
from .exits import Candle, find_exit
from .market import MarketError, market

log = logging.getLogger("trademaster.radar")
TTL = timedelta(hours=4)
MIN_SCORE = 55
TOP = 10
COOLDOWN = timedelta(hours=1)  # после сигнала по символу новый не создаётся, пока не пройдёт этот срок
SIGNAL_COLS = ("id,symbol,direction,score,entry_low,entry_high,stop_loss,take_profit,risk_reward,rationale,"
               "invalidation,features,expires_at,created_at").split(",")


def store(conn, sig, now):
    """Сохраняет сигнал, если по символу нет активного. Возвращает id или None."""
    if conn.execute("SELECT 1 FROM ai_signals WHERE symbol=%s AND status='active'", (sig["symbol"],)).fetchone():
        return None
    sid = str(uuid.uuid4())
    features = {**sig["features"], "entry": str(sig["entry"])}
    conn.execute("""INSERT INTO ai_signals(id,symbol,direction,score,entry_low,entry_high,stop_loss,take_profit,
        risk_reward,rationale,invalidation,features,status,expires_at,created_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'active',%s,%s)""",
                 (sid, sig["symbol"], sig["direction"], sig["score"], sig["entry_low"], sig["entry_high"],
                  sig["sl"], sig["tp"], sig["rr"], "\n".join(sig["reasons"]), sig["invalidation"],
                  json.dumps(features), now + TTL, now))
    return sid


def _signal(row):
    s = dict(zip(SIGNAL_COLS, row))
    feats = s["features"] if isinstance(s["features"], dict) else json.loads(s["features"])
    return {"id": str(s["id"]), "symbol": s["symbol"], "direction": s["direction"], "score": int(s["score"]),
            "entry": dec(feats.get("entry")) or r8((dec(s["entry_low"]) + dec(s["entry_high"])) / 2),
            "entry_low": dec(s["entry_low"]), "entry_high": dec(s["entry_high"]), "stop_loss": dec(s["stop_loss"]),
            "take_profit": dec(s["take_profit"]), "rr": dec(s["risk_reward"]),
            "reasons": s["rationale"].split("\n"), "invalidation": s["invalidation"],
            "features": {k: v for k, v in feats.items() if k != "entry"}, "expires_at": s["expires_at"],
            "created_at": s["created_at"]}


def list_active(conn, now):
    rows = conn.execute(f"SELECT {','.join(SIGNAL_COLS)} FROM ai_signals WHERE status='active' AND expires_at>%s "
                        "ORDER BY score DESC, created_at DESC", (now,)).fetchall()
    return [_signal(r) for r in rows]


def exists(conn, signal_id):
    try:
        sid = str(uuid.UUID(str(signal_id)))
    except ValueError:
        return False
    return conn.execute("SELECT 1 FROM ai_signals WHERE id=%s", (sid,)).fetchone() is not None


def stats(conn):
    counts = dict(conn.execute("SELECT result,count(*) FROM signal_outcomes GROUP BY result").fetchall())
    tp, sl, ex = (int(counts.get(k, 0)) for k in ("tp", "sl", "expired"))
    decided = tp + sl
    return {"resolved": tp + sl + ex, "tp": tp, "sl": sl, "expired": ex,
            "hit_rate": r8(D(tp) / decided * 100) if decided else None}


def resolve(conn, row, bars, now):
    """Проверяет один активный сигнал по минутным свечам. Возвращает результат ('tp','sl','expired') или None."""
    s = _signal(row)
    long = s["direction"] == "long"
    created = to_ms(s["created_at"])
    first = -(-created // 60_000) * 60_000
    after = sorted((b for b in bars if b["t"] >= first), key=lambda b: b["t"])
    ex = find_exit([Candle(b["t"], b["o"], b["h"], b["l"]) for b in after], "Buy" if long else "Sell", created,
                   s["stop_loss"], s["take_profit"], None, 60_000)
    if ex:
        result = ex.reason
        after = [b for b in after if b["t"] <= ex.time_ms]
    elif now_ms(now) > to_ms(s["expires_at"]):
        result = "expired"
    else:
        return None
    entry = s["entry"]
    if after:
        favorable = (max(b["h"] for b in after) - entry) if long else (entry - min(b["l"] for b in after))
        adverse = (entry - min(b["l"] for b in after)) if long else (max(b["h"] for b in after) - entry)
    else:
        favorable = adverse = D(0)
    pct = lambda x: r8(max(x, D(0)) / entry * 100)
    done = conn.execute("UPDATE ai_signals SET status='expired' WHERE id=%s AND status='active'", (s["id"],))
    if done.rowcount:
        conn.execute("""INSERT INTO signal_outcomes(signal_id,result,mfe_pct,mae_pct,resolved_at)
            VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                     (s["id"], result, pct(favorable), pct(adverse), from_ms(ex.time_ms) if ex else now))
    return result


# ---------- фоновые задачи ----------

def blocked_symbols(conn, now):
    """Символы, по которым сейчас нельзя создавать сигнал: есть активный или недавно созданный."""
    rows = conn.execute("SELECT DISTINCT symbol FROM ai_signals WHERE status='active' OR created_at>%s",
                        (now - COOLDOWN,)).fetchall()
    return {r[0] for r in rows}


def _blocked(now):
    with storage.connect() as conn:
        return blocked_symbols(conn, now)


def _active_rows():
    with storage.connect() as conn:
        return conn.execute(f"SELECT {','.join(SIGNAL_COLS)} FROM ai_signals WHERE status='active'").fetchall()


def _store(sig, now):
    with storage.connect() as conn:
        return store(conn, sig, now)


async def scan_market(now):
    taken = await asyncio.to_thread(_blocked, now)
    created = 0
    for sym in await market.top_symbols(TOP):
        if sym in taken:
            continue
        try:
            rules = await market.rules(sym)
            c15, c1h = await asyncio.gather(market.candles(sym, "15m", 200), market.candles(sym, "1h", 200))
        except MarketError:
            continue
        res = signals.scan(sym, rules["tick"], c15, c1h, now_ms(now))
        if res["signal"] and res["signal"]["score"] >= MIN_SCORE:
            created += bool(await asyncio.to_thread(_store, res["signal"], now))
    return created


async def resolve_all(now):
    rows = await asyncio.to_thread(_active_rows)
    by_symbol = {}
    for r in rows:
        by_symbol.setdefault(r[1], []).append(r)
    done = 0
    for sym, items in by_symbol.items():
        oldest = min(to_ms(r[SIGNAL_COLS.index("created_at")]) for r in items)
        minutes = (now_ms(now) - oldest) // 60_000 + 3
        try:
            bars = await market.candles(sym, "1m", min(max(minutes, 5), 1000))
        except MarketError:
            continue

        def run(items=items, bars=bars):
            with storage.connect() as conn:
                return sum(resolve(conn, r, bars, now) is not None for r in items)
        done += await asyncio.to_thread(run)
    return done


async def tick(now):
    created = await scan_market(now)
    resolved = await resolve_all(now)
    if created or resolved:
        log.info("radar: new=%s resolved=%s", created, resolved)
