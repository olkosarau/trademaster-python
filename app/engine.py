"""Ядро paper-торговли: проверки риска, исполнение по стакану, SL/TP/ликвидация, лимитные заявки,
леджер, статистика. Порт торгового движка оригинального приложения на Decimal и PostgreSQL.

Правила модуля:
* Функции синхронные и получают соединение `conn` (psycopg-совместимое: execute(sql, params) с %s).
  Вызывающий код открывает ОДНУ транзакцию на операцию; первым делом движок блокирует строку счёта
  (SELECT ... FOR UPDATE), поэтому параллельные запросы и воркер не портят баланс.
* Рыночные данные (цены, стаканы, свечи, правила инструментов) движок сам не запрашивает: их приносит
  вызывающий код. Так движок тестируется без сети.
* Деньги — Decimal, округление до 8 знаков (NUMERIC(24,8)).
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D, ROUND_FLOOR, ROUND_HALF_UP, localcontext

from .exits import Candle, find_exit
from .orderbook import fill_market
from .risk import Order, Portfolio, Rules, liquidation_price, rejection, round_tick

START_BALANCE = D("10000")
TAKER = D("0.00055")  # [VERIFY] базовая ставка Bybit — сверить с актуальной таблицей комиссий
MAKER = D("0.0002")
MMR = D("0.005")
MAX_PRICE_AGE_MS = 5_000
LIMIT_TTL = timedelta(days=7)
MIN_HOLD_MS = 60_000
Q8 = D("1e-8")

MESSAGES = {
    "INSTRUMENT_RULE": "Объём или цена не соответствуют правилам инструмента (мин. объём, шаг лота, шаг цены)",
    "PRICE_UNAVAILABLE": "Нет свежей цены, повторите через секунду",
    "SL_REQUIRED": "Стоп-лосс обязателен",
    "SL_INVALID": "Для Buy стоп должен быть ниже цены, для Sell — выше",
    "TP_INVALID": "Тейк-профит стоит не с той стороны",
    "RR_TOO_LOW": "R/R ниже 1.5",
    "LEVERAGE_TOO_HIGH": "Плечо в paper — от 1 до 10×",
    "RISK_TOO_HIGH": "Риск по сделке выше 2% эквити",
    "TOTAL_RISK_TOO_HIGH": "Суммарный риск выше 6% эквити",
    "INSUFFICIENT_MARGIN": "Недостаточно доступных средств для маржи",
    "SL_BEYOND_LIQUIDATION": "Ликвидация сработает раньше стопа — уменьшите плечо или приблизьте SL",
    "MAX_POSITIONS": "Не больше 3 открытых позиций",
}


class TradeError(Exception):
    def __init__(self, code, message=None, status=422):
        super().__init__(f"{code}: {message or MESSAGES.get(code, code)}")
        self.code, self.message, self.status = code, message or MESSAGES.get(code, code), status


# ---------- числа и время ----------

def dec(v):
    return None if v is None else (v if isinstance(v, D) else D(str(v)))


def r8(x):
    return D(x).quantize(Q8, rounding=ROUND_HALF_UP)


def floor_step(x, step):
    with localcontext() as ctx:
        ctx.prec = 80
        return r8((D(x) / step).to_integral_value(rounding=ROUND_FLOOR) * step)


def tick_round(x, tick):
    with localcontext() as ctx:
        ctx.prec = 80
        return r8(round_tick(D(x), tick))


def to_ms(v):
    if isinstance(v, datetime):
        dt = v
    else:
        dt = datetime.fromisoformat(str(v).replace(" ", "T"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def from_ms(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def rules_of(entry):
    return Rules(dec(entry["tick"]), dec(entry["step"]), dec(entry["min_qty"]), dec(entry["min_notional"]), MMR)


# ---------- доступ к данным ----------

TRADE_COLS = ("id,user_id,account_id,symbol,side,qty,leverage,avg_entry,avg_exit,stop_loss,take_profit,liq_price,"
              "initial_risk,initial_margin,realized_pnl,realized_gross,partial_closes,adds,sl_moved_away,fee_total,"
              "pnl_gross,pnl_net,roe_pct,rr_realized,rules_ok,status,close_reason,managed_by,entry_reason,"
              "client_order_id,price_source,opened_at,closed_at").split(",")
LIMIT_COLS = ("id,user_id,symbol,side,qty,price,leverage,stop_loss,take_profit,status,note,trade_id,"
              "client_order_id,created_at,expires_at").split(",")
NON_NUMERIC = {"id", "user_id", "account_id", "symbol", "side", "partial_closes", "adds", "sl_moved_away", "rules_ok",
               "status", "close_reason", "managed_by", "entry_reason", "client_order_id", "price_source",
               "opened_at", "closed_at", "trade_id", "note", "created_at", "expires_at"}


def _rows(cur, cols):
    out = []
    for row in cur.fetchall():
        item = dict(zip(cols, row))
        for k in cols:
            if k not in NON_NUMERIC:
                item[k] = dec(item[k])
        out.append(item)
    return out


def lock_account(conn, uid):
    row = conn.execute("SELECT id,balance,cycle FROM accounts WHERE user_id=%s AND mode='paper' FOR UPDATE",
                       (uid,)).fetchone()
    if not row:
        raise TradeError("NOT_FOUND", "Учебный счёт не найден", 404)
    return {"id": row[0], "balance": dec(row[1]), "cycle": row[2]}


def open_trades(conn, uid):
    return _rows(conn.execute(f"SELECT {','.join(TRADE_COLS)} FROM trades WHERE user_id=%s AND status='open' "
                              "ORDER BY id", (uid,)), TRADE_COLS)


def get_open(conn, uid, trade_id):
    rows = _rows(conn.execute(f"SELECT {','.join(TRADE_COLS)} FROM trades WHERE user_id=%s AND id=%s AND status='open'",
                              (uid, trade_id)), TRADE_COLS)
    if not rows:
        raise TradeError("NOT_FOUND", "Позиция не найдена или уже закрыта", 404)
    return rows[0]


def ledger(conn, acc_id, kind, amount, balance_after, trade_id, ref):
    # Уникальный индекс (account_id, type, ref) делает запись идемпотентной.
    conn.execute("""INSERT INTO ledger_entries(account_id,type,amount,balance_after,trade_id,ref)
        VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                 (acc_id, kind, r8(amount), r8(balance_after), trade_id, ref))


def set_balance(conn, acc, balance):
    acc["balance"] = r8(balance)
    conn.execute("UPDATE accounts SET balance=%s WHERE id=%s", (acc["balance"], acc["id"]))


# ---------- портфель ----------

def portfolio(balance, trades, prices):
    """Эквити, маржа и риск по открытым позициям. Нужны цены по ВСЕМ открытым символам."""
    upnl = used = risk = D(0)
    rows = []
    for t in trades:
        last = prices.get(t["symbol"])
        if last is None:
            raise TradeError("PRICE_UNAVAILABLE")
        sign = 1 if t["side"] == "Buy" else -1
        pnl = r8((last - t["avg_entry"]) * t["qty"] * sign)
        margin = t["avg_entry"] * t["qty"] / t["leverage"]
        upnl += pnl
        used += margin
        if t["stop_loss"]:
            risk += abs(t["avg_entry"] - t["stop_loss"]) * t["qty"]
        rows.append({**t, "last": last, "upnl": pnl, "roe": r8(pnl / margin * 100) if margin else D(0)})
    equity = r8(balance + upnl)
    return {"rows": rows, "equity": equity, "used_margin": r8(used), "available": r8(equity - used),
            "open_risk": r8(risk), "upnl": r8(upnl)}


def require_fresh(snap, now):
    if now_ms(now) - snap["ts"] > MAX_PRICE_AGE_MS:
        raise TradeError("PRICE_UNAVAILABLE")


def now_ms(now):
    return int(now.timestamp() * 1000)


def check(rules, side, qty, ref, sl, tp, leverage, pf, n_open):
    order = Order(side, tick_round(ref, rules.tick), qty, sl or None, tp or None, int(leverage))
    code = rejection(order, rules, Portfolio(pf["equity"], pf["available"], pf["open_risk"], n_open))
    if code:
        raise TradeError(code)


# ---------- открытие позиции ----------

def _insert_trade(conn, acc, uid, *, symbol, side, qty, leverage, avg, sl, tp, fee, client_order_id,
                  managed_by, entry_reason, source, opened_at, signal_id=None):
    lev = int(leverage)
    order = Order(side, avg, qty, sl, tp, lev)
    liq = r8(liquidation_price(order, MMR))
    risk = r8(abs(avg - sl) * qty)
    margin = r8(avg * qty / lev)
    trade_id = conn.execute("""INSERT INTO trades(user_id,account_id,mode,symbol,side,qty,leverage,avg_entry,
        stop_loss,take_profit,liq_price,initial_risk,initial_margin,fee_total,status,managed_by,entry_reason,
        client_order_id,price_source,opened_at,cycle,signal_id)
        VALUES (%s,%s,'paper',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'open',%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                            (uid, acc["id"], symbol, side, qty, lev, r8(avg), sl, tp or None, liq, risk, margin,
                             fee, managed_by, entry_reason, client_order_id, source, opened_at, acc["cycle"],
                             signal_id)
                            ).fetchone()[0]
    set_balance(conn, acc, acc["balance"] - fee)
    ledger(conn, acc["id"], "fee", -fee, acc["balance"], trade_id, f"fee:open:{trade_id}")
    return trade_id


def place_market(conn, uid, p, snap, rules_entry, prices, now):
    """p: client_order_id, symbol, side, qty, leverage, stop_loss, take_profit, entry_reason, managed_by."""
    acc = lock_account(conn, uid)
    dup = conn.execute("SELECT id FROM trades WHERE user_id=%s AND client_order_id=%s",
                       (uid, p["client_order_id"])).fetchone()
    if dup:
        return dup[0], True
    open_ = open_trades(conn, uid)
    if any(t["symbol"] == p["symbol"] for t in open_):
        raise TradeError("POSITION_EXISTS", "По символу уже есть позиция — сначала закройте её")
    require_fresh(snap, now)
    rules = rules_of(rules_entry)
    pf = portfolio(acc["balance"], open_, {**prices, p["symbol"]: snap["last"]})
    qty = floor_step(p["qty"], rules.step)
    sl = tick_round(p["stop_loss"], rules.tick) if p.get("stop_loss") else D(0)
    tp = tick_round(p["take_profit"], rules.tick) if p.get("take_profit") else D(0)
    check(rules, p["side"], qty, snap["last"], sl, tp, p["leverage"], pf, len(open_))
    buy = p["side"] == "Buy"
    try:
        avg, _ = fill_market(snap["asks"] if buy else snap["bids"], qty)
    except ValueError:
        raise TradeError("INSUFFICIENT_LIQUIDITY", "В стакане не хватает глубины") from None
    avg = r8(avg)
    if (sl >= avg) if buy else (sl <= avg):
        raise TradeError("SL_INVALID", "После проскальзывания стоп оказался по другую сторону входа")
    fee = r8(avg * qty * TAKER)
    trade_id = _insert_trade(conn, acc, uid, symbol=p["symbol"], side=p["side"], qty=qty, leverage=p["leverage"],
                             avg=avg, sl=sl, tp=tp, fee=fee, client_order_id=p["client_order_id"],
                             managed_by=p.get("managed_by", "manual"), entry_reason=p.get("entry_reason", "manual"),
                             source=snap["source"], opened_at=now, signal_id=p.get("signal_id"))
    return trade_id, False


# ---------- закрытие ----------

def close_trade(conn, acc, t, exit_price, reason, closed_at):
    sign = 1 if t["side"] == "Buy" else -1
    margin = t["initial_margin"] or r8(t["avg_entry"] * t["qty"] / t["leverage"])
    liquidated = reason == "liquidation"
    gross = -r8(margin) if liquidated else r8((exit_price - t["avg_entry"]) * t["qty"] * sign)
    fee_close = D(0) if liquidated else r8(exit_price * t["qty"] * TAKER)
    gross_total = r8(gross + t["realized_gross"])
    net = r8(gross - fee_close + t["realized_pnl"])
    held = to_ms(closed_at) - to_ms(t["opened_at"])
    rules_ok = (not liquidated) and (not t["sl_moved_away"]) and bool(t["stop_loss"]) and held >= MIN_HOLD_MS
    conn.execute("""UPDATE trades SET status=%s,close_reason=%s,avg_exit=%s,fee_total=%s,pnl_gross=%s,pnl_net=%s,
        roe_pct=%s,rr_realized=%s,rules_ok=%s,closed_at=%s WHERE id=%s AND status='open'""",
                 ("liquidated" if liquidated else "closed", reason, r8(exit_price), r8(t["fee_total"] + fee_close),
                  gross_total, net, r8(net / margin * 100) if margin else D(0),
                  r8(gross_total / t["initial_risk"]) if t["initial_risk"] else D(0), rules_ok, closed_at, t["id"]))
    set_balance(conn, acc, acc["balance"] + gross - fee_close)
    ledger(conn, acc["id"], "trade_pnl", gross, acc["balance"] + fee_close, t["id"], f"pnl:{t['id']}")
    if fee_close:
        ledger(conn, acc["id"], "fee", -fee_close, acc["balance"], t["id"], f"fee:close:{t['id']}")
    return {"id": t["id"], "symbol": t["symbol"], "reason": reason, "pnl_net": net}


def close_position(conn, uid, trade_id, snap, now):
    acc = lock_account(conn, uid)
    t = get_open(conn, uid, trade_id)
    require_fresh(snap, now)
    try:
        avg, _ = fill_market(snap["bids"] if t["side"] == "Buy" else snap["asks"], t["qty"])
    except ValueError:
        raise TradeError("INSUFFICIENT_LIQUIDITY", "В стакане не хватает глубины") from None
    return close_trade(conn, acc, t, r8(avg), "manual", now)


def partial_close(conn, uid, trade_id, qty_in, snap, rules_entry, now):
    acc = lock_account(conn, uid)
    t = get_open(conn, uid, trade_id)
    rules = rules_of(rules_entry)
    require_fresh(snap, now)
    qty = floor_step(qty_in, rules.step)
    if qty < rules.min_qty or qty * t["avg_entry"] < rules.min_notional:
        raise TradeError("INSTRUMENT_RULE", f"Минимальная часть — {rules.min_qty} (от {rules.min_notional} USDT)")
    rest = r8(t["qty"] - qty)
    if rest <= 0:
        raise TradeError("QTY_TOO_BIG", "Это весь объём — закройте позицию целиком")
    if rest < rules.min_qty or rest * t["avg_entry"] < rules.min_notional:
        raise TradeError("QTY_TOO_BIG", "Остаток меньше минимума по инструменту — закройте позицию целиком")
    try:
        avg, _ = fill_market(snap["bids"] if t["side"] == "Buy" else snap["asks"], qty)
    except ValueError:
        raise TradeError("INSUFFICIENT_LIQUIDITY", "В стакане не хватает глубины") from None
    sign = 1 if t["side"] == "Buy" else -1
    gross = r8((avg - t["avg_entry"]) * qty * sign)
    fee = r8(avg * qty * TAKER)
    net = r8(gross - fee)
    set_balance(conn, acc, acc["balance"] + gross - fee)
    seq = t["partial_closes"] + 1
    ledger(conn, acc["id"], "trade_pnl", gross, acc["balance"] + fee, t["id"], f"pnl:part:{t['id']}:{seq}")
    ledger(conn, acc["id"], "fee", -fee, acc["balance"], t["id"], f"fee:part:{t['id']}:{seq}")
    risk = r8(abs(t["avg_entry"] - t["stop_loss"]) * rest) if t["stop_loss"] else t["initial_risk"]
    margin = r8(t["avg_entry"] * rest / t["leverage"])
    conn.execute("""UPDATE trades SET qty=%s,initial_risk=%s,initial_margin=%s,fee_total=%s,realized_pnl=%s,
        realized_gross=%s,partial_closes=%s WHERE id=%s""",
                 (rest, risk, margin, r8(t["fee_total"] + fee), r8(t["realized_pnl"] + net),
                  r8(t["realized_gross"] + gross), seq, t["id"]))
    return {"qty": qty, "exit": r8(avg), "pnl_net": net, "left": rest}


def add_to_position(conn, uid, trade_id, qty_in, snap, rules_entry, prices, now):
    acc = lock_account(conn, uid)
    t = get_open(conn, uid, trade_id)
    rules = rules_of(rules_entry)
    require_fresh(snap, now)
    qty = floor_step(qty_in, rules.step)
    if qty < rules.min_qty or qty * t["avg_entry"] < rules.min_notional:
        raise TradeError("INSTRUMENT_RULE", f"Минимальный объём — {rules.min_qty} (от {rules.min_notional} USDT)")
    if not t["stop_loss"]:
        raise TradeError("SL_REQUIRED", "Без стоп-лосса усреднение запрещено")
    buy = t["side"] == "Buy"
    try:
        avg, _ = fill_market(snap["asks"] if buy else snap["bids"], qty)
    except ValueError:
        raise TradeError("INSUFFICIENT_LIQUIDITY", "В стакане не хватает глубины") from None
    avg = r8(avg)
    new_qty = r8(t["qty"] + qty)
    new_avg = r8((t["avg_entry"] * t["qty"] + avg * qty) / new_qty)
    if (t["stop_loss"] >= new_avg) if buy else (t["stop_loss"] <= new_avg):
        raise TradeError("SL_INVALID", "Стоп оказался не с той стороны от новой средней — сначала передвиньте стоп")
    pf = portfolio(acc["balance"], open_trades(conn, uid), {**prices, t["symbol"]: snap["last"]})
    if r8(avg * qty / t["leverage"]) > pf["available"]:
        raise TradeError("INSUFFICIENT_MARGIN", "Недостаточно свободных средств для усреднения")
    risk = r8(abs(new_avg - t["stop_loss"]) * new_qty)
    if risk > pf["equity"] * D("0.06"):
        raise TradeError("TOTAL_RISK_TOO_HIGH", "Риск по позиции выше 6% эквити")
    fee = r8(avg * qty * TAKER)
    set_balance(conn, acc, acc["balance"] - fee)
    seq = t["adds"] + 1
    ledger(conn, acc["id"], "fee", -fee, acc["balance"], t["id"], f"fee:add:{t['id']}:{seq}")
    liq = r8(liquidation_price(Order(t["side"], new_avg, new_qty, t["stop_loss"], None, int(t["leverage"])), MMR))
    conn.execute("""UPDATE trades SET qty=%s,avg_entry=%s,liq_price=%s,initial_risk=%s,initial_margin=%s,fee_total=%s,
        adds=%s WHERE id=%s""",
                 (new_qty, new_avg, liq, risk, r8(new_avg * new_qty / t["leverage"]), r8(t["fee_total"] + fee),
                  seq, t["id"]))
    return {"qty": qty, "price": avg, "avg_entry": new_avg, "total": new_qty}


def update_protection(conn, uid, trade_id, sl_in, tp_in, snap, rules_entry, now):
    lock_account(conn, uid)
    t = get_open(conn, uid, trade_id)
    rules = rules_of(rules_entry)
    require_fresh(snap, now)
    buy = t["side"] == "Buy"
    sl = tick_round(sl_in, rules.tick)
    if sl <= 0:
        raise TradeError("SL_REQUIRED")
    if (sl >= snap["last"]) if buy else (sl <= snap["last"]):
        raise TradeError("SL_INVALID", "Стоп стоит не с той стороны от цены")
    if t["liq_price"] and ((sl <= t["liq_price"]) if buy else (sl >= t["liq_price"])):
        raise TradeError("SL_BEYOND_LIQUIDATION", "Стоп за ценой ликвидации")
    old_sl = t["stop_loss"]
    moved_away = bool(old_sl) and ((sl < old_sl) if buy else (sl > old_sl))
    tp = t["take_profit"]
    if tp_in:
        tp = tick_round(tp_in, rules.tick)
        if (tp <= snap["last"]) if buy else (tp >= snap["last"]):
            raise TradeError("TP_INVALID")
    conn.execute("UPDATE trades SET stop_loss=%s,take_profit=%s,sl_moved_away=%s WHERE id=%s",
                 (sl, tp, bool(t["sl_moved_away"] or moved_away), t["id"]))
    return {"stop_loss": sl, "take_profit": tp}


# ---------- лимитные заявки ----------

def place_limit(conn, uid, p, snap, rules_entry, prices, now):
    lock_account_row = lock_account(conn, uid)
    dup = conn.execute("SELECT id FROM limit_orders WHERE user_id=%s AND client_order_id=%s",
                       (uid, p["client_order_id"])).fetchone()
    if dup:
        return dup[0], True
    open_ = open_trades(conn, uid)
    if any(t["symbol"] == p["symbol"] for t in open_):
        raise TradeError("POSITION_EXISTS", "По символу уже есть позиция — закройте её")
    if conn.execute("SELECT 1 FROM limit_orders WHERE user_id=%s AND symbol=%s AND status='pending'",
                    (uid, p["symbol"])).fetchone():
        raise TradeError("LIMIT_EXISTS", "По символу уже есть активная лимитная заявка")
    require_fresh(snap, now)
    rules = rules_of(rules_entry)
    pf = portfolio(lock_account_row["balance"], open_, prices)
    price = tick_round(p["price"], rules.tick)
    qty = floor_step(p["qty"], rules.step)
    sl = tick_round(p["stop_loss"], rules.tick) if p.get("stop_loss") else D(0)
    tp = tick_round(p["take_profit"], rules.tick) if p.get("take_profit") else D(0)
    check(rules, p["side"], qty, price, sl, tp, p["leverage"], pf, len(open_))
    order_id = conn.execute("""INSERT INTO limit_orders(user_id,symbol,side,qty,price,leverage,stop_loss,take_profit,
        status,client_order_id,created_at,expires_at,note) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'pending',%s,%s,%s,%s)
        RETURNING id""", (uid, p["symbol"], p["side"], qty, price, int(p["leverage"]), sl, tp or None,
                          p["client_order_id"], now, now + LIMIT_TTL, f"цена при постановке {snap['last']}")).fetchone()[0]
    return order_id, False


def cancel_limit(conn, uid, order_id):
    cur = conn.execute("""UPDATE limit_orders SET status='canceled',note='отменена вручную'
        WHERE id=%s AND user_id=%s AND status='pending'""", (order_id, uid))
    if not cur.rowcount:
        raise TradeError("NOT_FOUND", "Заявка не найдена или уже не активна", 404)


def pending_limits(conn, uid):
    return _rows(conn.execute(f"SELECT {','.join(LIMIT_COLS)} FROM limit_orders WHERE user_id=%s AND status='pending' "
                              "ORDER BY id", (uid,)), LIMIT_COLS)


def _bars(candles):
    return [Candle(c["t"], c["o"], c["h"], c["l"]) for c in candles]


def sync_limits(conn, uid, candles, rules_by_symbol, prices, now):
    """Исполняет заявки, цену которых коснулась минутная свеча после постановки. Исполнение — по цене заявки
    (maker-комиссия), без проскальзывания. Заявки, не прошедшие проверки риска, отклоняются."""
    acc = lock_account(conn, uid)
    pending = pending_limits(conn, uid)
    if not pending:
        return []
    filled = []
    for o in pending:
        if to_ms(o["expires_at"]) < now_ms(now):
            conn.execute("UPDATE limit_orders SET status='expired',note='истёк срок действия' WHERE id=%s", (o["id"],))
            continue
        bars = candles.get(o["symbol"])
        rules_entry = rules_by_symbol.get(o["symbol"])
        if not bars or not rules_entry:
            continue
        first = -(-to_ms(o["created_at"]) // 60_000) * 60_000
        buy = o["side"] == "Buy"
        hit = next((b for b in sorted(bars, key=lambda b: b["t"])
                    if b["t"] >= first and ((b["l"] <= o["price"]) if buy else (b["h"] >= o["price"]))), None)
        if not hit:
            continue
        try:
            open_ = open_trades(conn, uid)
            if any(t["symbol"] == o["symbol"] for t in open_):
                raise TradeError("POSITION_EXISTS", "По символу уже есть позиция")
            rules = rules_of(rules_entry)
            pf = portfolio(acc["balance"], open_, prices)
            check(rules, o["side"], o["qty"], o["price"], o["stop_loss"], o["take_profit"] or D(0),
                  o["leverage"], pf, len(open_))
            fee = r8(o["price"] * o["qty"] * MAKER)
            trade_id = _insert_trade(conn, acc, uid, symbol=o["symbol"], side=o["side"], qty=o["qty"],
                                     leverage=o["leverage"], avg=o["price"], sl=o["stop_loss"],
                                     tp=o["take_profit"] or D(0), fee=fee, client_order_id=f"lim-{o['id']}",
                                     managed_by="manual", entry_reason="manual", source="limit",
                                     opened_at=from_ms(hit["t"] + 59_999))
            conn.execute("UPDATE limit_orders SET status='filled',trade_id=%s,note=%s WHERE id=%s",
                         (trade_id, f"исполнена по {o['price']}", o["id"]))
            filled.append({"id": o["id"], "symbol": o["symbol"], "side": o["side"], "price": o["price"]})
        except TradeError as e:
            conn.execute("UPDATE limit_orders SET status='rejected',note=%s WHERE id=%s", (e.message, o["id"]))
    return filled


# ---------- SL / TP / ликвидация ----------

def sync_exits(conn, uid, candles, now):
    """Проигрывает 1-минутные свечи с момента открытия каждой позиции (high/low), а не мгновенную цену."""
    if not conn.execute("SELECT 1 FROM trades WHERE user_id=%s AND status='open' LIMIT 1", (uid,)).fetchone():
        return []
    acc = lock_account(conn, uid)
    closed = []
    for t in open_trades(conn, uid):
        bars = candles.get(t["symbol"])
        if not bars:
            continue
        ex = find_exit(_bars(bars), t["side"], to_ms(t["opened_at"]), t["stop_loss"] or None,
                       t["take_profit"] or None, t["liq_price"] or None, 60_000)
        if ex:
            at = max(ex.time_ms, to_ms(t["opened_at"]))
            closed.append(close_trade(conn, acc, t, ex.price, ex.reason, from_ms(min(at, now_ms(now)))))
    return closed


def needed_symbols(conn, uid):
    """Символы и самое раннее время, по которым нужны минутные свечи для проверки выходов и лимиток."""
    out = {}
    for sym, ts in conn.execute("SELECT symbol,opened_at FROM trades WHERE user_id=%s AND status='open'",
                                (uid,)).fetchall():
        out[sym] = min(out.get(sym, to_ms(ts)), to_ms(ts))
    for sym, ts in conn.execute("SELECT symbol,created_at FROM limit_orders WHERE user_id=%s AND status='pending'",
                                (uid,)).fetchall():
        out[sym] = min(out.get(sym, to_ms(ts)), to_ms(ts))
    return out


# ---------- статистика и состояние ----------

def stats(closed, start=START_BALANCE):
    eq = peak = start
    max_dd = gp = gl = rr = D(0)
    wins = 0
    for t in sorted(closed, key=lambda t: to_ms(t["closed_at"])):
        eq += t["pnl_net"] or 0
        peak = max(peak, eq)
        max_dd = max(max_dd, (peak - eq) / peak * 100)
        if (t["pnl_net"] or 0) > 0:
            wins += 1
            gp += t["pnl_net"]
        else:
            gl += t["pnl_net"] or 0
        rr += t["rr_realized"] or 0
    n = len(closed)
    return {"count": n, "wins": wins, "winrate": r8(D(wins) / n * 100) if n else D(0),
            "profit_factor": r8(gp / abs(gl)) if gl else (None if gp else D(0)),
            "avg_rr": r8(rr / n) if n else D(0), "max_dd": r8(max_dd), "pnl": r8(eq - start)}


def state(conn, uid, prices):
    acc = conn.execute("SELECT id,balance,cycle FROM accounts WHERE user_id=%s AND mode='paper'", (uid,)).fetchone()
    if not acc:
        raise TradeError("NOT_FOUND", "Учебный счёт не найден", 404)
    balance = dec(acc[1])
    pf = portfolio(balance, open_trades(conn, uid), prices)
    hist = _rows(conn.execute(f"SELECT {','.join(TRADE_COLS)} FROM trades WHERE user_id=%s AND status<>'open' "
                              "AND cycle=%s ORDER BY id DESC LIMIT 300", (uid, acc[2])), TRADE_COLS)
    return {"account": {"id": acc[0], "balance": balance, "equity": pf["equity"], "available": pf["available"],
                        "used_margin": pf["used_margin"], "upnl": pf["upnl"], "open_risk": pf["open_risk"],
                        "start_balance": START_BALANCE, "cycle": acc[2]},
            "positions": pf["rows"], "history": hist[:50], "stats": stats(hist),
            "limits": pending_limits(conn, uid)}


def reset(conn, uid, now):
    acc = lock_account(conn, uid)
    if conn.execute("SELECT 1 FROM trades WHERE user_id=%s AND status='open' LIMIT 1", (uid,)).fetchone():
        raise TradeError("OPEN_POSITIONS", "Сначала закройте все позиции")
    conn.execute("UPDATE limit_orders SET status='canceled',note='сброс счёта' WHERE user_id=%s AND status='pending'",
                 (uid,))
    cycle = acc["cycle"] + 1
    adj = r8(START_BALANCE - acc["balance"])
    conn.execute("UPDATE accounts SET balance=%s,cycle=%s WHERE id=%s", (START_BALANCE, cycle, acc["id"]))
    ledger(conn, acc["id"], "adjustment", adj, START_BALANCE, None, f"reset:{cycle}")
    return {"cycle": cycle, "balance": START_BALANCE}


def public(obj):
    """Для JSON: Decimal → строка, datetime → ISO."""
    if isinstance(obj, D):
        return format(obj.normalize(), "f") if obj else "0"
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {k: public(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [public(v) for v in obj]
    return obj
