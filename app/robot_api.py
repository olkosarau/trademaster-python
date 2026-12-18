from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field

from . import engine, exchange, robot, service, storage
from .bybit_private import ExchangeError, credentials
from .cabinet import principal
from .models import Input
import json
from psycopg.errors import UniqueViolation

router = APIRouter(prefix="/api/v1/robot")


Mode = Literal["paper", "bybit_demo", "live"]


class Settings(Input):
    acknowledge: Mode | None = None
    backtest_reviewed: bool = False
    control: Literal["auto_confirm", "auto"] = "auto_confirm"
    risk_pct: float = Field(0.5, gt=0, le=2)
    total_pct: float = Field(3, gt=0, le=6)
    positions: int = Field(2, ge=1, le=3)
    leverage: int = Field(3, ge=1, le=10)
    daily_trades: int = Field(6, ge=1, le=20)
    daily_loss_pct: float = Field(2, gt=0, le=10)
    losses: int = Field(4, ge=1, le=10)
    drawdown_pct: float = Field(8, gt=0, le=30)


@router.get("")
def view(mode: Mode | None = None, user=Depends(principal)):
    with storage.connect() as conn:
        active = conn.execute(
            """SELECT mode FROM bot_instances WHERE user_id=%s
            ORDER BY (status IN ('running','paused')) DESC, updated_at DESC LIMIT 1""",
            (user[0],),
        ).fetchone()
        mode = mode or (active[0] if active else "paper")
        bot = robot.read(conn, user[0], mode)
        if not bot:
            return dict(
                status="stopped",
                mode=mode,
                exchange_history=[],
                control="auto_confirm",
                limits=robot.DEFAULTS,
                decisions=[],
            )
        cols = "id,symbol,status,scenario,reason,expires_at,created_at,trade_id".split(
            ","
        )
        rows = conn.execute(
            f"SELECT {','.join(cols)} FROM bot_decisions WHERE bot_id=%s ORDER BY id DESC LIMIT 30",
            (bot["id"],),
        ).fetchall()
        explanations=dict(conn.execute("""SELECT d.id,s.rationale FROM bot_decisions d JOIN ai_signals s
            ON s.id::text=d.scenario->>'id' WHERE d.bot_id=%s AND d.id=ANY(%s)""",(bot["id"],[r[0] for r in rows])).fetchall())
        history = []
        summary = None
        if mode != "paper":
            account = conn.execute(
                "SELECT equity,available,synced_at FROM accounts WHERE id=%s",
                (bot["account_id"],),
            ).fetchone()
            if account and account[2]:
                summary = dict(
                    equity=str(account[0]),
                    available=str(account[1]),
                    synced_at=account[2],
                )
            fields = "decision_id,symbol,payload,remaining,state,link,order_id,filled,avg_price,fees,net_pnl,created_at,closed_at".split(
                ","
            )
            history = [
                dict(zip(fields, r))
                for r in conn.execute(
                    f"SELECT {','.join(fields)} FROM exchange_entries WHERE bot_id=%s ORDER BY decision_id DESC LIMIT 30",
                    (bot["id"],),
                ).fetchall()
            ]
        for entry in history:
            payload=entry.pop("payload")
            entry.update(side=payload["side"],stop_loss=payload["stopLoss"],take_profit=payload["takeProfit"])
            entry["commands"]=[dict(zip(("id","kind","amount","state","note"),x)) for x in conn.execute(
                "SELECT id,kind,amount,state,note FROM position_commands WHERE decision_id=%s ORDER BY created_at DESC LIMIT 5",
                (entry["decision_id"],))]
        bot.pop("exchange_key", None)
        return {
            **bot,
            "exchange_history": engine.public(history),
            "exchange_account": summary,
            "decisions": [dict(zip(cols, r),rationale=explanations.get(r[0])) for r in rows],
        }


@router.post("/{command}")
def control(
    command: Literal["start", "stop", "kill", "reset"],
    body: Settings | None = None,
    mode: Mode = "paper",
    user=Depends(principal),
):
    uid = user[0]
    with storage.connect() as conn:
        acc = engine.lock_account(conn, uid)
        if mode != "paper":
            acc_id = conn.execute(
                """INSERT INTO accounts(user_id,mode) VALUES(%s,%s) ON CONFLICT(user_id,mode)
                DO UPDATE SET mode=excluded.mode RETURNING id""",
                (uid, mode),
            ).fetchone()[0]
            acc = {"id": acc_id, "cycle": 1}
        bot = robot.init(conn, uid, acc, mode)
        now = service.utcnow()
        status = bot["status"]
        if command == "kill":
            robot.transition(conn, bot, "halted", "Ручная аварийная остановка", now)
        elif command == "stop" and status in ("running", "stopped"):
            robot.transition(conn, bot, "stopped", "Остановлен пользователем", now)
        elif command == "reset" and (
            status == "halted" or bot["halt_reason"] == "Серия убытков"
        ):
            # Explicit acknowledgement starts a new peak/streak observation period.
            conn.execute(
                """UPDATE bot_instances SET peak_equity=NULL,streak_since=%s,heartbeat=NULL,
                account_cycle=%s WHERE id=%s""",
                (now, acc["cycle"], bot["id"]),
            )
            robot.transition(
                conn, bot, "stopped", "Блокировка сброшена пользователем", now
            )
        elif command == "start" and status == "stopped":
            settings = body or Settings(control=bot["control"], **bot["limits"])
            other = conn.execute(
                """SELECT mode FROM bot_instances WHERE user_id=%s AND mode<>%s
                AND status IN ('running','paused')""",
                (uid, mode),
            ).fetchone()
            if other:
                raise HTTPException(
                    409, f"Сначала остановите робота в среде {other[0]}."
                )
            if mode != "paper":
                if settings.acknowledge != mode:
                    raise HTTPException(
                        422, "Подтвердите предупреждение для выбранной среды."
                    )
                if mode == "live" and settings.leverage > 5:
                    raise HTTPException(422, "Максимальное плечо в Live — 5×.")
                try:
                    exchange.eligible(conn, uid, mode)
                    if mode == "live":
                        paper = conn.execute(
                            """SELECT 1 FROM trades WHERE user_id=%s AND mode='paper'
                            AND managed_by='bot' AND closed_at IS NOT NULL LIMIT 1""",
                            (uid,),
                        ).fetchone()
                        demo = conn.execute(
                            """SELECT 1 FROM exchange_entries e JOIN bot_instances b ON b.id=e.bot_id
                            WHERE b.user_id=%s AND b.mode='bybit_demo' AND e.state='closed' LIMIT 1""",
                            (uid,),
                        ).fetchone()
                        if not (paper and demo and settings.backtest_reviewed):
                            raise ExchangeError(
                                "Для Live завершите хотя бы одну сделку роботом в Paper и Demo и подтвердите проверку бэктеста"
                            )
                    kid, client = credentials(conn, uid, mode)
                    account_ref = exchange.account_identity(client)
                    previous = conn.execute(
                        "SELECT params->>'exchange_uid' FROM bot_instances WHERE id=%s",
                        (bot["id"],),
                    ).fetchone()[0]
                    if previous and previous != account_ref:
                        raise ExchangeError(
                            "Этот робот уже связан с другим счётом Bybit"
                        )
                    conn.execute(
                        """UPDATE bot_instances SET params=params || %s::jsonb WHERE id=%s""",
                        (
                            json.dumps(
                                {
                                    "exchange_uid": account_ref,
                                    "backtest_reviewed": settings.backtest_reviewed,
                                }
                            ),
                            bot["id"],
                        ),
                    )
                    equity, available = exchange.wallet(client)
                    conn.execute(
                        "UPDATE accounts SET equity=%s,available=%s,synced_at=now() WHERE id=%s",
                        (equity, available, acc["id"]),
                    )
                    if equity <= 0:
                        raise ExchangeError(
                            "Для запуска требуется положительное эквити USDT"
                        )
                except (KeyError, ValueError, TypeError, ArithmeticError, IndexError):
                    raise HTTPException(
                        502, "Bybit вернул неполные данные счёта."
                    ) from None
                except UniqueViolation:
                    raise HTTPException(
                        409, "Этот счёт Bybit уже закреплён за другим роботом."
                    ) from None
                except ExchangeError as exc:
                    raise HTTPException(409, str(exc)) from None
                conn.execute(
                    "UPDATE bot_instances SET exchange_key=%s WHERE id=%s",
                    (kid, bot["id"]),
                )
            conn.execute(
                """UPDATE bot_instances SET control=%s,limits=%s,heartbeat=%s,started_at=%s
                WHERE id=%s""",
                (
                    settings.control,
                    json.dumps(
                        settings.model_dump(
                            exclude={"control", "acknowledge", "backtest_reviewed"}
                        )
                    ),
                    now,
                    now,
                    bot["id"],
                ),
            )
            robot.transition(conn, bot, "running", "Запущен пользователем", now)
        else:
            raise HTTPException(409, "Команда недоступна в текущем состоянии робота.")
    return {"ok": True}


@router.post("/decisions/{decision_id}/{choice}")
def decide(
    decision_id: int,
    choice: Literal["accept", "reject"],
    mode: Mode = "paper",
    user=Depends(principal),
):
    with storage.connect() as conn:
        engine.lock_account(conn, user[0])
        bot = robot.read(conn, user[0], mode)
        if not bot:
            raise HTTPException(404, "Предложение не найдено.")
        now = service.utcnow()
        result = conn.execute(
            """UPDATE bot_decisions SET status=%s,reason=%s,decided_at=%s
            WHERE bot_id=%s AND id=%s AND status='proposed' AND expires_at>%s
            AND EXISTS (SELECT 1 FROM bot_instances WHERE id=%s AND status='running' AND control='auto_confirm')""",
            (
                "confirmed" if choice == "accept" else "rejected",
                "Подтверждено" if choice == "accept" else "Отклонено",
                now,
                bot["id"],
                decision_id,
                now,
                bot["id"],
            ),
        )
        if not result.rowcount:
            raise HTTPException(409, "Предложение истекло или уже обработано.")
    return {"ok": True}


@router.post("/entries/{decision_id}/resolve")
def resolve_missing(
    decision_id: int, mode: Literal["bybit_demo", "live"], user=Depends(principal)
):
    """Explicitly retire an unsent intent. Never retries or places an order."""
    from datetime import timedelta

    uid = user[0]
    with storage.connect() as conn:
        engine.lock_account(conn, uid)
        bot = robot.read(conn, uid, mode)
        if not bot or bot["status"] != "halted":
            raise HTTPException(409, "Сначала остановите робота аварийной кнопкой.")
        row = conn.execute(
            """SELECT symbol,link,created_at FROM exchange_entries
            WHERE bot_id=%s AND decision_id=%s AND state='sending' FOR UPDATE""",
            (bot["id"], decision_id),
        ).fetchone()
        if not row:
            raise HTTPException(409, "Запись уже обработана.")
        symbol, link, created = row
        now = service.utcnow()
        if now - created < timedelta(minutes=5) or now - created > timedelta(days=7):
            raise HTTPException(
                409, "Проверка доступна с пятой минуты до семи суток после отправки."
            )
        try:
            exchange.eligible(conn, uid, mode)
            _, client = credentials(conn, uid, mode, bot["exchange_key"])
            params = dict(category="linear", symbol=symbol, orderLinkId=link)
            history_params = {
                **params,
                "startTime": engine.to_ms(created) - 1000,
                "endTime": engine.now_ms(now),
            }
            if (
                client.pages("/v5/order/realtime", **params)
                or client.pages("/v5/order/history", **history_params)
                or client.pages("/v5/execution/list", **history_params)
                or any(
                    engine.dec(p["size"]) > 0
                    for p in client.pages(
                        "/v5/position/list", category="linear", symbol=symbol
                    )
                )
            ):
                raise HTTPException(
                    409,
                    "Найдены заявка, исполнение или позиция. Запись сохранена для сверки.",
                )
        except ExchangeError as exc:
            raise HTTPException(409, str(exc)) from None
        conn.execute(
            "UPDATE exchange_entries SET state='cancelled' WHERE decision_id=%s",
            (decision_id,),
        )
        exchange.record(
            conn,
            decision_id,
            "blocked",
            "После проверки оператором ордер и исполнения на Bybit не найдены",
        )
    return {"ok": True}
