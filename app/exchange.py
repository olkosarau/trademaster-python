"""Bybit robot. Durable intent precedes submit; ambiguity is resolved by lookup only."""

import asyncio
import json
import logging
import os
from datetime import timedelta
from decimal import Decimal as D
from uuid import uuid4

from . import engine, providers, robot, service, storage
from .bybit_private import ExchangeError, Refused, Transient, credentials
from .market import MarketError, market

log = logging.getLogger("trademaster.exchange")
ACTIVE = "('sending','accepted','open')"
LINEAR = {"category": "linear", "settleCoin": "USDT"}


def owner(conn, uid):
    row = conn.execute("SELECT telegram_id FROM users WHERE id=%s", (uid,)).fetchone()
    return bool(
        row and row[0] and str(row[0]) == os.getenv("LIVE_OWNER_TELEGRAM_ID", "")
    )


def eligible(conn, uid, mode):
    if mode == "live" and not owner(conn, uid):
        raise ExchangeError(
            "Live доступен владельцу, указанному в LIVE_OWNER_TELEGRAM_ID на VPS"
        )


def account_identity(client):
    info = client.request("/v5/user/query-api")
    try:
        providers.policy(info)
    except providers.Rejected as exc:
        raise ExchangeError(exc.detail) from None
    if not str(info.get("userID", "")).isdigit():
        raise ExchangeError("Биржа не подтвердила владельца ключа")
    return str(info["userID"])


def wallet(client):
    if client.request("/v5/account/info").get("marginMode") != "ISOLATED_MARGIN":
        raise ExchangeError("Выберите изолированную маржу в Bybit UTA")
    data = client.request(
        "/v5/account/wallet-balance", {"accountType": "UNIFIED", "coin": "USDT"}
    )
    coin = next(
        (c for a in data["list"] for c in a["coin"] if c["coin"] == "USDT"), None
    )
    if not coin:
        raise ExchangeError("На счёте Bybit нет USDT")
    available = D(coin["walletBalance"]) - sum(
        D(coin[k]) for k in ("totalPositionIM", "totalOrderIM", "locked", "bonus")
    )
    return D(coin["equity"]), available


def entries(conn, bot):
    cols = "decision_id,symbol,link,payload,state,order_id,filled,created_at,executions".split(
        ","
    )
    rows = conn.execute(
        f"SELECT {','.join(cols)} FROM exchange_entries WHERE bot_id=%s AND state IN {ACTIVE} ORDER BY decision_id",
        (bot["id"],),
    ).fetchall()
    return [dict(zip(cols, row)) for row in rows]


def record(conn, did, status, reason):
    conn.execute(
        "UPDATE bot_decisions SET status=%s,reason=%s,decided_at=now() WHERE id=%s",
        (status, reason, did),
    )


def reconcile(conn, client, entry, position, now):
    did = entry["decision_id"]
    sym = entry["symbol"]
    filled = entry["filled"]
    payload = entry["payload"]
    executions = entry["executions"]
    if entry["state"] != "open":
        filt = dict(category="linear", symbol=sym, orderLinkId=entry["link"])
        orders = client.pages("/v5/order/realtime", **filt) or client.pages(
            "/v5/order/history", **filt
        )
        if not orders:
            if now - entry["created_at"] > timedelta(seconds=30):
                raise ExchangeError(
                    "Bybit пока не подтвердил отправленную заявку. Повторная отправка заблокирована"
                )
            return False
        order = orders[0]
        if (
            order["orderLinkId"] != entry["link"]
            or order["side"] != payload["side"]
            or order["symbol"] != sym
            or D(order["qty"]) != D(payload["qty"])
        ):
            raise ExchangeError("Реквизиты ордера на Bybit отличаются от отправленных")
        if order["orderStatus"] not in (
            "Filled",
            "Cancelled",
            "PartiallyFilledCanceled",
            "Rejected",
            "Deactivated",
        ):
            return False
        filled = D(order["cumExecQty"] or 0)
        if not filled:
            conn.execute(
                "UPDATE exchange_entries SET state='cancelled',order_id=%s WHERE decision_id=%s",
                (order["orderId"], did),
            )
            record(conn, did, "blocked", "IOC завершён без исполнения")
            return True
        fills = client.pages(
            "/v5/execution/list",
            category="linear",
            symbol=sym,
            orderId=order["orderId"],
        )
        fills = {
            f["execId"]: f
            for f in fills
            if f["orderId"] == order["orderId"] and f["execType"] == "Trade"
        }
        if sum(D(f["execQty"]) for f in fills.values()) != filled:
            return False
        executions = list(fills.values())
        avg = sum(D(f["execPrice"]) * D(f["execQty"]) for f in fills.values()) / filled
        fees = sum(D(f["execFee"]) for f in fills.values())
        conn.execute(
            """UPDATE exchange_entries SET state='open',order_id=%s,filled=%s,avg_price=%s,fees=%s,
            executions=%s WHERE decision_id=%s""",
            (
                order["orderId"],
                filled,
                avg,
                fees,
                json.dumps(list(fills.values())),
                did,
            ),
        )
        record(
            conn, did, "executed", "Bybit исполнил " + str(filled) + " по " + str(avg)
        )
    remaining = D(position["size"]) if position else D(0)
    if position:
        if (
            position["side"] != payload["side"]
            or int(position["positionIdx"]) != 0
            or D(position.get("stopLoss") or 0) != D(payload["stopLoss"])
            or D(position.get("takeProfit") or 0) != D(payload["takeProfit"])
            or remaining > filled
        ):
            raise ExchangeError(
                "Размер, направление или защита позиции расходятся с журналом"
            )
        liq = D(position.get("liqPrice") or 0)
        if liq and (
            (liq >= D(payload["stopLoss"]))
            if position["side"] == "Buy"
            else (liq <= D(payload["stopLoss"]))
        ):
            raise ExchangeError("Стоп находится за ценой ликвидации")
    conn.execute("UPDATE exchange_entries SET remaining=%s WHERE decision_id=%s",(remaining,did))
    if remaining == filled:
        return True
    exits = {}
    start = min(
        (int(f["execTime"]) for f in executions if f.get("execTime")),
        default=engine.to_ms(entry["created_at"]),
    )
    last = engine.now_ms(now)
    while start <= last:
        end = min(start + 604800000 - 1, last)
        for row in client.pages(
            "/v5/position/closed-pnl",
            category="linear",
            symbol=sym,
            startTime=start,
            endTime=end,
        ):
            if (
                int(row["updatedTime"]) >= engine.to_ms(entry["created_at"])
                and row["side"] != payload["side"]
            ):
                exits[row["orderId"]] = row
        start = end + 1
    if sum(D(x["closedSize"]) for x in exits.values()) != filled - remaining:
        if now - entry["created_at"] < timedelta(seconds=30):
            return False
        raise ExchangeError("Ожидается сверка закрытого объёма с Bybit")
    pnl = sum(D(x["closedPnl"]) for x in exits.values())
    closed = (
        engine.from_ms(max(int(x["updatedTime"]) for x in exits.values()))
        if not remaining
        else None
    )
    conn.execute(
        "UPDATE exchange_entries SET exits=%s,net_pnl=%s,closed_at=%s,state=%s WHERE decision_id=%s",
        (
            json.dumps(list(exits.values())),
            pnl,
            closed,
            "open" if remaining else "closed",
            did,
        ),
    )
    return True


def portfolio(conn, bot, client, now):
    equity, available = wallet(client)
    positions = [
        p for p in client.pages("/v5/position/list", **LINEAR) if D(p["size"]) > 0
    ]
    by_symbol = {p["symbol"]: p for p in positions}
    tracked = entries(conn, bot)
    symbols = {e["symbol"] for e in tracked}
    if set(by_symbol) - symbols or len(by_symbol) != len(positions):
        raise ExchangeError(
            "На счёте обнаружена сторонняя позиция. Используйте отдельный счёт робота"
        )
    ready = True
    for entry in tracked:
        if conn.execute("SELECT 1 FROM position_commands WHERE decision_id=%s AND state='sending' AND kind='stop'",(entry["decision_id"],)).fetchone():
            ready=False
            continue
        if not reconcile(conn, client, entry, by_symbol.get(entry["symbol"]), now):
            ready = False
    links = {e["link"] for e in tracked}
    if conn.execute("""SELECT 1 FROM position_commands c JOIN exchange_entries e ON e.decision_id=c.decision_id
        WHERE e.bot_id=%s AND c.state IN ('queued','sending') LIMIT 1""",(bot["id"],)).fetchone():
        ready=False
    for o in client.pages("/v5/order/realtime", **LINEAR):
        protected = o["symbol"] in symbols and (
            o.get("reduceOnly") or o.get("closeOnTrigger")
        )
        if o.get("orderLinkId") not in links and not protected:
            raise ExchangeError("На Bybit есть сторонняя заявка")
    risk = sum(
        abs(D(p["avgPrice"]) - D(p.get("stopLoss") or 0)) * D(p["size"])
        for p in positions
    )
    conn.execute(
        "UPDATE accounts SET equity=%s,available=%s,synced_at=now() WHERE id=%s",
        (equity, available, bot["account_id"]),
    )
    return dict(
        equity=equity, available=available, open_risk=risk, rows=positions
    ), ready


def jobs():
    with storage.connect() as conn:
        return conn.execute(f"""SELECT user_id,mode FROM bot_instances b WHERE mode<>'paper'
            AND (status IN ('running','paused') OR EXISTS(SELECT 1 FROM exchange_entries e
            WHERE e.bot_id=b.id AND e.state IN {ACTIVE}) OR EXISTS (SELECT 1 FROM position_commands c JOIN exchange_entries e ON c.decision_id=e.decision_id WHERE e.bot_id=b.id AND c.state IN ('queued','sending')))""").fetchall()


def candidate(uid, mode):
    with storage.connect() as conn:
        bot = robot.read(conn, uid, mode)
        return (
            robot.todo(conn, bot, service.utcnow())[2].get("symbol")
            if bot["status"] == "running"
            else None
        )


def halt(conn, bot, reason):
    if bot["status"] != "halted" or bot["halt_reason"] != reason:
        robot.transition(conn, bot, "halted", reason, service.utcnow())


def process(conn, uid, mode, symbol, rules, quote):
    engine.lock_account(conn, uid)
    bot = robot.read(conn, uid, mode)
    now = service.utcnow()
    if bot["status"] not in ("running", "paused") and not entries(conn, bot):
        return
    try:
        kid, client = credentials(conn, uid, mode, bot["exchange_key"])
        pf, ready = portfolio(conn, bot, client, now)
        if bot["status"] not in ("running", "paused"):
            return
        eligible(conn, uid, mode)
        limit = robot.safety(
            conn, bot, {"id": bot["account_id"], "cycle": 1}, pf["equity"], now
        )
        if limit:
            if (bot["status"], bot["halt_reason"]) != limit:
                robot.transition(conn, bot, *limit, now)
            return
        if bot["status"] == "paused":
            if bot["halt_reason"] == "Дневной убыток" and bot["day_utc"] != now.date():
                robot.transition(conn, bot, "running", "Начались новые сутки UTC", now)
            return
        if not ready:
            return
        did, state, sig, expires = robot.todo(conn, bot, now)
        if state == "idle":
            conn.execute(
                """INSERT INTO bot_decisions(bot_id,symbol,decision,status,features,reason,decision_key)
              VALUES(%s,'—','skip','blocked','{}','Нет нового сигнала',%s) ON CONFLICT DO NOTHING""",
                (bot["id"], f"idle:{bot['id']}:{int(now.timestamp()) // 60}"),
            )
            return
        if did and expires <= now:
            record(conn, did, "expired", "Срок предложения истёк")
            return
        if state == "proposed" or sig["symbol"] != symbol:
            return
        snap = quote() if rules else None
        if not snap or not rules:
            raise ExchangeError("Нет свежей котировки Bybit")
        engine.require_fresh(snap, service.utcnow())
        if not did:
            sig = {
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
                """INSERT INTO bot_decisions(bot_id,symbol,decision,status,scenario,features,reason,decision_key,
                expires_at) VALUES (%s,%s,'open','confirmed',%s,'{}','Сигнал радара',%s,%s) RETURNING id""",
                (
                    bot["id"],
                    symbol,
                    json.dumps(engine.public(sig)),
                    f"{bot['id']}:{sig['id']}",
                    expires,
                ),
            ).fetchone()[0]
        try:
            if not conn.execute(
                "SELECT 1 FROM ai_signals WHERE id=%s AND status='active' AND expires_at>now()",
                (sig["id"],),
            ).fetchone():
                raise engine.TradeError("INACTIVE", "Сигнал истёк")
            count = conn.execute(
                """SELECT count(*) FROM exchange_entries WHERE bot_id=%s AND filled>0
                AND created_at >= %s""",
                (bot["id"], now.replace(hour=0, minute=0, second=0, microsecond=0)),
            ).fetchone()[0]
            if count >= bot["limits"]["daily_trades"]:
                raise engine.TradeError("DAY", "Достигнут лимит сделок за сутки UTC")
            order = robot.order_plan(
                sig, bot["limits"], pf, [], rules, snap, sig.get("qty")
            )
            if state == "new" and bot["control"] == "auto_confirm":
                sig.update(qty=str(order["qty"]), leverage=order["leverage"])
                conn.execute(
                    "UPDATE bot_decisions SET scenario=%s,status='proposed',reason='Ожидает решения' WHERE id=%s",
                    (json.dumps(engine.public(sig)), did),
                )
                return
            conn.execute("UPDATE bot_decisions SET reference_price=%s WHERE id=%s",((snap["asks"][0][0]+snap["bids"][0][0])/2,did))
            price = snap["asks" if order["side"] == "Buy" else "bids"][0][0]
            if not D(sig["entry_low"]) <= price <= D(sig["entry_high"]):
                raise engine.TradeError("RANGE", "Цена вышла из диапазона")
            link = "tm" + uuid4().hex
            payload = dict(
                category="linear",
                symbol=symbol,
                side=order["side"],
                orderType="Limit",
                timeInForce="IOC",
                price=format(price, "f"),
                qty=format(order["qty"], "f"),
                positionIdx=0,
                orderLinkId=link,
                stopLoss=format(order["stop_loss"], "f"),
                takeProfit=format(order["take_profit"], "f"),
                slTriggerBy="LastPrice",
                tpTriggerBy="LastPrice",
                tpslMode="Full",
            )
            conn.execute(
                """INSERT INTO exchange_entries(decision_id,bot_id,key_id,link,symbol,payload,state)
                VALUES(%s,%s,%s,%s,%s,%s,'sending')""",
                (did, bot["id"], kid, link, symbol, json.dumps(payload)),
            )
            return did, snap
        except engine.TradeError as exc:
            record(conn, did, "blocked", exc.message)
    except Transient as exc:
        # Сеть или лимиты Bybit: воркер жив, биржевые SL/TP на месте. Пропускаем тик без остановки робота.
        log.warning("bot %s %s: временный сбой Bybit: %s", uid, mode, exc)
        conn.execute("UPDATE bot_instances SET heartbeat=%s WHERE id=%s", (now, bot["id"]))
        return
    except (
        ExchangeError,
        engine.TradeError,
        ValueError,
        KeyError,
        TypeError,
        ArithmeticError,
        IndexError,
    ) as exc:
        halt(
            conn,
            bot,
            str(exc)
            if isinstance(exc, ExchangeError)
            else "Не удалось проверить данные и риск на Bybit",
        )


def submit(conn, uid, mode, did, snap):
    engine.lock_account(conn, uid)
    bot = robot.read(conn, uid, mode)
    row = conn.execute(
        """SELECT e.payload,e.key_id,d.expires_at,d.status,d.scenario FROM exchange_entries e
        JOIN bot_decisions d ON d.id=e.decision_id WHERE e.decision_id=%s AND e.state='sending' FOR UPDATE""",
        (did,),
    ).fetchone()
    if not row:
        return
    payload, kid, expires, status, scenario = row
    attempted = False
    try:
        if bot["status"] != "running" or status != "confirmed":
            raise ExchangeError("Вход отменён до отправки")
        eligible(conn, uid, mode)
        _, client = credentials(conn, uid, mode, kid)
        lev = str(bot["limits"]["leverage"])
        try:
            client.request(
                "/v5/position/set-leverage",
                dict(
                    category="linear",
                    symbol=payload["symbol"],
                    buyLeverage=lev,
                    sellLeverage=lev,
                ),
                post=True,
            )
        except Refused as exc:
            if exc.code != 110043:  # already configured
                raise
        now = service.utcnow()
        if (
            now >= expires
            or not conn.execute(
                "SELECT 1 FROM ai_signals WHERE id=%s AND status='active' AND expires_at>%s FOR SHARE",
                (scenario["id"], now),
            ).fetchone()
        ):
            raise ExchangeError("Сигнал истёк до отправки")
        engine.require_fresh(snap, now)
        attempted = True
        ack = client.request("/v5/order/create", payload, post=True)
        if not ack.get("orderId") or ack.get("orderLinkId") != payload["orderLinkId"]:
            raise ExchangeError("Нет однозначного подтверждения приёма Bybit")
        conn.execute(
            "UPDATE exchange_entries SET state='accepted',order_id=%s WHERE decision_id=%s",
            (ack["orderId"], did),
        )
        conn.execute(
            "UPDATE bot_decisions SET reason='Заявка отправлена. Ожидается исполнение' WHERE id=%s",
            (did,),
        )
    except (ExchangeError, engine.TradeError) as exc:
        if (
            not attempted
            or isinstance(exc, Refused)
            and exc.code in (10001, 10003, 10004, 10005, 110004, 110007, 110017)
        ):
            conn.execute(
                "UPDATE exchange_entries SET state='rejected' WHERE decision_id=%s",
                (did,),
            )
            record(conn, did, "blocked", str(exc))
        # Временный сбой до отправки заявки не повод для остановки: вход отменён, заявка не уходила.
        early_transient = isinstance(exc, Transient) and not attempted
        if bot["status"] == "running" and not early_transient:
            halt(conn, bot, str(exc))


def run(uid, mode, symbol, rules, quote):
    with storage.connect() as conn:
        # Session lock survives the commit separating intent from external submission.
        if not conn.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s,0))",
            (f"exchange:{uid}:{mode}",),
        ).fetchone()[0]:
            return
        intent = process(conn, uid, mode, symbol, rules, quote)
        conn.commit()
        if intent:
            submit(conn, uid, mode, *intent)


async def tick(uid, mode):
    symbol = await asyncio.to_thread(candidate, uid, mode)
    rules = None
    if symbol:
        try:
            rules = await market.rules(symbol)
        except MarketError:
            pass
    loop = asyncio.get_running_loop()

    def quote():
        # Read the book after account reconciliation, immediately before sizing.
        try:
            return asyncio.run_coroutine_threadsafe(
                market.snapshot(symbol), loop
            ).result(timeout=12)
        except (MarketError, TimeoutError):
            return None

    await asyncio.to_thread(run, uid, mode, symbol, rules, quote)
