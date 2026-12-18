"""Owner-authorized, reduce-only management of tracked exchange positions."""

import asyncio
from datetime import timedelta
from decimal import Decimal as D
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException
from . import engine, exchange, robot, service, storage
from .bybit_private import credentials, ExchangeError, Refused, Transient
from .cabinet import principal
from .models import Input, Money
from .market import MarketError, market

router = APIRouter(prefix="/api/v1")
Mode = Literal["bybit_demo", "live"]


class Command(Input):
    request_id: UUID
    mode: Mode
    symbol: str
    kind: Literal["partial", "close", "stop"]
    amount: Money
    expected: Money


@router.post("/positions/{did}/commands")
def queue(did: int, body: Command, user=Depends(principal)):
    uid = user[0]
    with storage.connect() as conn:
        engine.lock_account(conn, uid)
        bot = robot.read(conn, uid, body.mode)
        if not bot:
            raise HTTPException(404, "Позиция не найдена")
        try:
            exchange.eligible(conn, uid, body.mode)
        except ExchangeError as exc:
            raise HTTPException(403, str(exc)) from None
        entry = conn.execute(
            """SELECT symbol,COALESCE(remaining,filled),state FROM exchange_entries WHERE decision_id=%s AND bot_id=%s""",
            (did, bot["id"]),
        ).fetchone()
        if not entry or entry[0] != body.symbol:
            raise HTTPException(404, "Позиция не найдена")
        duplicate = conn.execute(
            "SELECT decision_id,kind,amount,expected FROM position_commands WHERE id=%s",
            (body.request_id,),
        ).fetchone()
        if duplicate:
            if duplicate != (did, body.kind, body.amount, body.expected):
                raise HTTPException(409, "Команда с этим номером уже существует")
            return {"queued": True}
        if entry[2] != "open" or body.expected != entry[1] or body.amount <= 0:
            raise HTTPException(409, "Обновите данные позиции")
        if (
            body.kind == "close"
            and body.amount != body.expected
            or body.kind == "partial"
            and body.amount >= body.expected
        ):
            raise HTTPException(422, "Проверьте объём закрытия")
        if not conn.execute(
            """INSERT INTO position_commands VALUES(%s,%s,%s,%s,%s,'queued','Ожидает воркера',now())
                ON CONFLICT DO NOTHING RETURNING id""",
            (body.request_id, did, body.kind, body.amount, body.expected),
        ).fetchone():
            raise HTTPException(409, "Дождитесь сверки предыдущей команды")
    return {"queued": True}


class Emergency(Input):
    mode: Mode


@router.post("/positions/emergency-close")
def emergency_close(body: Emergency, user=Depends(principal)):
    """Блокирует робота и ставит в очередь воркера закрытие всех отслеживаемых позиций среды (reduce-only, рынок)."""
    uid = user[0]
    with storage.connect() as conn:
        engine.lock_account(conn, uid)
        bot = robot.read(conn, uid, body.mode)
        if not bot:
            raise HTTPException(404, "Робот этой среды не найден")
        try:
            exchange.eligible(conn, uid, body.mode)
        except ExchangeError as exc:
            raise HTTPException(403, str(exc)) from None
        if bot["status"] != "halted":
            robot.transition(conn, bot, "halted", "Аварийное закрытие позиций", service.utcnow())
        rows = conn.execute(
            """SELECT decision_id,COALESCE(remaining,filled) FROM exchange_entries
            WHERE bot_id=%s AND state='open' AND COALESCE(remaining,filled)>0""", (bot["id"],)).fetchall()
        queued = 0
        for did, size in rows:
            if conn.execute(
                """INSERT INTO position_commands VALUES(%s,%s,'close',%s,%s,'queued','Аварийное закрытие',now())
                ON CONFLICT DO NOTHING RETURNING id""", (uuid4(), did, size, size)).fetchone():
                queued += 1
    return {"queued": queued, "open": len(rows)}


def mark(conn, cid, state, note):
    conn.execute(
        "UPDATE position_commands SET state=%s,note=%s WHERE id=%s", (state, note, cid)
    )


def pending(uid, mode):
    with storage.connect() as conn:
        return conn.execute(
            """SELECT c.id,e.symbol FROM position_commands c JOIN exchange_entries e ON e.decision_id=c.decision_id
        JOIN bot_instances b ON b.id=e.bot_id WHERE b.user_id=%s AND b.mode=%s AND c.state IN ('queued','sending')
        ORDER BY c.created_at LIMIT 1""",
            (uid, mode),
        ).fetchone()


def operate(uid, mode, cid, rules):
    with storage.connect() as conn:
        if not conn.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s,0))",
            (f"exchange:{uid}:{mode}",),
        ).fetchone()[0]:
            return
        engine.lock_account(conn, uid)
        bot = robot.read(conn, uid, mode)
        row = conn.execute(
            """SELECT c.kind,c.amount,c.expected,c.state,c.created_at,e.decision_id,e.symbol,e.payload,e.state
            FROM position_commands c JOIN exchange_entries e ON e.decision_id=c.decision_id WHERE c.id=%s AND e.bot_id=%s
            AND c.state IN ('queued','sending') FOR UPDATE""",
            (cid, bot["id"]),
        ).fetchone()
        if not row:
            return
        kind, amount, expected, state, created, did, sym, p, e_state = row
        link = "tx" + cid.hex
        sent = False
        try:
            exchange.eligible(conn, uid, mode)
            _, client = credentials(conn, uid, mode, bot["exchange_key"])
            pos = next(
                (
                    x
                    for x in client.pages(
                        "/v5/position/list", category="linear", symbol=sym
                    )
                    if int(x["positionIdx"]) == 0 and D(x["size"]) > 0
                ),
                None,
            )
            if state == "sending":
                if kind == "stop" and (
                    not pos or D(pos.get("stopLoss") or 0) == amount
                ):
                    if pos:
                        conn.execute(
                            """UPDATE exchange_entries SET payload=jsonb_set(payload,'{stopLoss}',to_jsonb(%s::text))
                             WHERE decision_id=%s""",
                            (str(amount), did),
                        )
                    mark(
                        conn,
                        cid,
                        "done",
                        "Стоп подтверждён" if pos else "Позиция закрыта",
                    )
                    return
                if kind != "stop":
                    query = dict(category="linear", symbol=sym, orderLinkId=link)
                    orders = client.pages(
                        "/v5/order/realtime", **query
                    ) or client.pages("/v5/order/history", **query)
                    if orders and (
                        orders[0].get("orderLinkId") != link
                        or orders[0].get("symbol") != sym
                    ):
                        exchange.halt(
                            conn, bot, "Bybit вернул другую заявку при сверке команды"
                        )
                        return
                    if orders and orders[0]["orderStatus"] in (
                        "Cancelled",
                        "Rejected",
                        "Filled",
                        "PartiallyFilledCanceled",
                        "Deactivated",
                    ):
                        actual = D(orders[0].get("cumExecQty") or 0)
                        if actual and pos and D(pos["size"]) > expected - actual:
                            return
                        mark(
                            conn,
                            cid,
                            "done" if actual else "failed",
                            "Bybit подтвердил закрытый объём " + str(actual),
                        )
                        return
                if service.utcnow() - created > timedelta(seconds=90):
                    exchange.halt(
                        conn,
                        bot,
                        "Не подтверждена команда позиции "
                        + link
                        + "; требуется сверка на Bybit",
                    )
                return
            if (
                not pos
                or e_state != "open"
                or D(pos["size"]) != expected
                or pos["side"] != p["side"]
                or service.utcnow() - created > timedelta(seconds=60)
                or not rules
            ):
                mark(
                    conn,
                    cid,
                    "failed",
                    "Позиция изменилась, команда устарела или нет правил инструмента",
                )
                return
            if kind == "stop":
                old = D(pos.get("stopLoss") or 0)
                mark_price = D(pos["markPrice"])
                valid = (
                    old <= amount < mark_price
                    if p["side"] == "Buy"
                    else mark_price < amount <= old
                )
                if not valid or amount % rules["tick"] or old != D(p["stopLoss"]):
                    mark(
                        conn,
                        cid,
                        "failed",
                        "Стоп должен уменьшать риск и соответствовать шагу цены",
                    )
                    return
                path = "/v5/position/trading-stop"
                payload = dict(
                    category="linear",
                    symbol=sym,
                    positionIdx=0,
                    tpslMode="Full",
                    stopLoss=str(amount),
                    takeProfit=p["takeProfit"],
                    slTriggerBy="LastPrice",
                    tpTriggerBy="LastPrice",
                )
            else:
                if amount % rules["step"] or (
                    kind == "partial"
                    and (
                        amount < rules["min_qty"]
                        or expected - amount < rules["min_qty"]
                    )
                ):
                    mark(
                        conn,
                        cid,
                        "failed",
                        "Объём или остаток не соответствует шагу лота",
                    )
                    return
                path = "/v5/order/create"
                payload = dict(
                    category="linear",
                    symbol=sym,
                    positionIdx=0,
                    side="Sell" if p["side"] == "Buy" else "Buy",
                    orderType="Market",
                    qty=str(amount),
                    reduceOnly=True,
                    orderLinkId=link,
                )
            mark(conn, cid, "sending", "Ожидается подтверждение Bybit")
            conn.commit()  # crash after this point only performs lookup
            engine.lock_account(conn, uid)
            _, client = credentials(conn, uid, mode, bot["exchange_key"])
            sent = True
            try:
                client.request(path, payload, post=True)
            except Refused as exc:
                if exc.code in (10001, 10003, 10004, 10005, 110017):
                    mark(conn, cid, "failed", str(exc))
                else:
                    exchange.halt(conn, bot, str(exc))
        except Transient as exc:
            # До отправки команда просто ждёт следующего тика; после отправки результат неоднозначен.
            if sent:
                exchange.halt(conn, bot, "Ошибка управления позицией: " + str(exc))
        except (ExchangeError, ArithmeticError, ValueError, KeyError) as exc:
            exchange.halt(
                conn,
                bot,
                "Ошибка управления позицией: "
                + (
                    str(exc)
                    if isinstance(exc, ExchangeError)
                    else "неполные данные Bybit"
                ),
            )


async def tick(uid, mode):
    cmd = await asyncio.to_thread(pending, uid, mode)
    if cmd:
        try:
            rules = await market.rules(cmd[1])
        except MarketError:
            rules = None
        await asyncio.to_thread(operate, uid, mode, cmd[0], rules)


@router.post("/position-commands/{cid}/resolve")
def resolve(cid: UUID, mode: Mode, user=Depends(principal)):
    uid = user[0]
    with storage.connect() as conn:
        engine.lock_account(conn, uid)
        bot = robot.read(conn, uid, mode)
        row = conn.execute(
            """SELECT c.kind,c.created_at,c.expected,e.payload,e.state FROM position_commands c JOIN exchange_entries e
            ON c.decision_id=e.decision_id WHERE c.id=%s AND e.bot_id=%s AND c.state='sending' FOR UPDATE""",
            (cid, bot["id"] if bot else None),
        ).fetchone()
        if not row or bot["status"] != "halted":
            raise HTTPException(
                409, "Команда должна ожидать сверки, робот должен быть заблокирован"
            )
        kind, created, expected, p, state = row
        now = service.utcnow()
        if not timedelta(minutes=5) <= now - created <= timedelta(days=6):
            raise HTTPException(409, "Проверка доступна с пятой минуты до шести суток")
        try:
            exchange.eligible(conn, uid, mode)
            _, client = credentials(conn, uid, mode, bot["exchange_key"])
            pos = [
                x
                for x in client.pages(
                    "/v5/position/list", category="linear", symbol=p["symbol"]
                )
                if D(x["size"]) > 0
            ]
            if (
                state != "open"
                or len(pos) != 1
                or D(pos[0]["size"]) != expected
                or pos[0]["side"] != p["side"]
                or D(pos[0].get("stopLoss") or 0) != D(p["stopLoss"])
                or D(pos[0].get("takeProfit") or 0) != D(p["takeProfit"])
            ):
                raise HTTPException(
                    409, "Позиция или защита уже изменились. Требуется сверка"
                )
            if kind != "stop":
                q = dict(
                    category="linear", symbol=p["symbol"], orderLinkId="tx" + cid.hex
                )
                window = dict(
                    startTime=engine.to_ms(created) - 1000, endTime=engine.now_ms(now)
                )
                if (
                    client.pages("/v5/order/realtime", **q)
                    or client.pages("/v5/order/history", **q, **window)
                    or client.pages("/v5/execution/list", **q, **window)
                ):
                    raise HTTPException(
                        409, "Bybit содержит ордер или исполнение по команде"
                    )
            mark(
                conn,
                cid,
                "failed",
                "Проверено владельцем: изменения на Bybit отсутствуют",
            )
        except ExchangeError as exc:
            raise HTTPException(409, str(exc)) from None
    return {"ok": True}
