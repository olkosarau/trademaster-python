"""Authenticated strategy replay and observed execution metrics."""

import asyncio
import json
from decimal import Decimal as D
from typing import Annotated, Literal
from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field
from . import engine, robot, radar, service, signals, storage
from .cabinet import principal
from .market import MarketError, market
from .models import Input

router = APIRouter(prefix="/api/v1/research")
BPS = D(10000)
Positive = Annotated[D, Field(gt=0, le=1_000_000_000, allow_inf_nan=False)]
Rate = Annotated[D, Field(ge=0, le=200, allow_inf_nan=False)]


class Replay(Input):
    symbol: str = Field(default="BTCUSDT", pattern=r"^[A-Z0-9]{2,18}USDT$")
    template_mode: Literal["paper", "bybit_demo", "live"] = "paper"
    days: int = Field(default=3, ge=1, le=7)
    capital: Positive = D(10000)
    notional: Positive = D(1000)
    fee_bps: Rate = D("5.5")
    spread_bps: Rate = D(2)
    slip_bps: Rate = D(2)
    funding_8h_bps: Rate = D(1)
    analytics_hour: D = Field(default=0, ge=0, le=100000, allow_inf_nan=False)
    trades_hour: Positive = D(1)
    input_tokens_hour: int = Field(default=0, ge=0, le=1_000_000_000)
    output_tokens_hour: int = Field(default=0, ge=0, le=1_000_000_000)
    input_per_million: Rate = D(0)
    output_per_million: Rate = D(0)

    @property
    def hourly(self):
        return self.analytics_hour + (
            self.input_tokens_hour * self.input_per_million
            + self.output_tokens_hour * self.output_per_million
        ) / D(1000000)


def economics(p):
    fees = p.notional * p.fee_bps * 2 / BPS
    spread = p.notional * p.spread_bps / BPS
    slip = p.notional * p.slip_bps * 2 / BPS
    funding = p.notional * p.funding_8h_bps / (8 * BPS)
    analysis = p.hourly / p.trades_hour
    total = fees + spread + slip + funding + analysis
    return dict(
        fees=fees,
        spread=spread,
        slippage=slip,
        funding=funding,
        analytics=analysis,
        hourly=p.hourly,
        total=total,
        break_even_pct=100 * total / p.notional,
    )


def count_moves(bars, pct):
    if not bars or pct <= 0:
        return None
    anchor = bars[0]["o"]
    count = 0
    for bar in bars:
        if abs(bar["c"] / anchor - 1) * 100 >= pct:
            count += 1
            anchor = bar["c"]
    return count


def replay(p, bars, hours, rules, now, limits=None):
    limits = limits or robot.DEFAULTS
    bars = [b for b in bars if b["t"] + 900000 <= now]
    start = len(bars) - p.days * 96
    if start < signals.MIN_HISTORY_15M or len(hours) < signals.MIN_HISTORY_1H:
        raise ValueError("Недостаточно истории для прогрева стратегии")
    test = bars[start:]
    if any(b["t"] - a["t"] != 900000 for a, b in zip(bars, bars[1:])) or any(
        b["t"] - a["t"] != 3600000 for a, b in zip(hours, hours[1:])
    ):
        raise ValueError("Разрыв в истории Bybit")
    if (
        len([h for h in hours if h["t"] + 3600000 <= test[0]["t"]])
        < signals.MIN_HISTORY_1H
    ):
        raise ValueError("Недостаточно часовых свечей")
    friction = (p.spread_bps / 2 + p.slip_bps) / BPS
    equity = peak = p.capital
    drawdown = fees = funding = slip = spread = D(0)
    pos = None
    trades = []
    skipped = 0
    day = None
    previous_signal = -(10**15)
    streak = 0
    halted = daily_pause = False
    risk_pct = D(str(min(limits["risk_pct"], limits["total_pct"]))) / 100
    for i, b in enumerate(test, start):
        ts = b["t"]
        if day != ts // 86400000:
            day = ts // 86400000
            day_equity = (
                equity if not pos else equity + pos[1] * pos[3] * (b["o"] - pos[2])
            )
            day_count = 0
            daily_pause = False
        if (
            pos is None
            and not (daily_pause or halted)
            and day_count < limits["daily_trades"]
            and ts - previous_signal >= 3600000
        ):
            sig = signals.scan(
                p.symbol,
                rules["tick"],
                bars[max(0, i - 200) : i],
                [h for h in hours if h["t"] + 3600000 <= ts][-200:],
                ts,
            )["signal"]
            if sig and sig["score"] >= radar.MIN_SCORE:
                sign = 1 if sig["direction"] == "long" else -1
                entry = b["o"] * (1 + sign * friction)
                previous_signal = ts
                unit_risk = (
                    abs(entry - sig["sl"]) + (entry + sig["sl"]) * p.fee_bps / BPS
                )
                capacity = (
                    min(
                        p.notional / entry,
                        max(equity, D(0))
                        / (entry * (1 / D(limits["leverage"]) + p.fee_bps / BPS)),
                        equity * risk_pct / unit_risk,
                    )
                    if unit_risk
                    else D(0)
                )
                qty = engine.floor_step(capacity, rules["step"])
                if (
                    qty >= rules["min_qty"]
                    and qty * entry >= rules["min_notional"]
                    and sig["entry_low"] <= entry <= sig["entry_high"]
                    and sign * (entry - sig["sl"]) > 0
                    and sign * (sig["tp"] - entry)
                    >= D("1.5") * sign * (entry - sig["sl"])
                ):
                    day_count += 1
                    pos = (sig, sign, entry, qty, ts)
                    fee = qty * entry * p.fee_bps / BPS
                    equity -= fee
                    fees += fee
                    slip += qty * b["o"] * p.slip_bps / BPS
                    spread += qty * b["o"] * p.spread_bps / (2 * BPS)
                else:
                    skipped += 1
        equity -= p.hourly / 4
        mark = equity
        if pos:
            sig, sign, entry, qty, opened = pos
            charge = qty * entry * p.funding_8h_bps / (32 * BPS)
            equity -= charge
            funding += charge
            sl, tp = sig["sl"], sig["tp"]
            stop = b["l"] <= sl if sign == 1 else b["h"] >= sl
            target = b["h"] >= tp if sign == 1 else b["l"] <= tp
            if stop or target or i == len(bars) - 1:
                reason = "SL" if stop else "TP" if target else "Конец периода"
                raw = (
                    (min(b["o"], sl) if sign == 1 else max(b["o"], sl))
                    if stop
                    else tp
                    if target
                    else b["c"]
                )
                price = raw * (1 - sign * friction)
                exit_fee = qty * price * p.fee_bps / BPS
                pnl = qty * sign * (price - entry)
                fees += exit_fee
                equity += pnl - exit_fee
                slip += qty * raw * p.slip_bps / BPS
                spread += qty * raw * p.spread_bps / (2 * BPS)
                trades.append(
                    dict(
                        opened=opened,
                        closed=ts,
                        side=sig["direction"],
                        entry=entry,
                        exit=price,
                        qty=qty,
                        reason=reason,
                        why=sig["reasons"],
                        net_before_analytics=pnl
                        - exit_fee
                        - qty * entry * p.fee_bps / BPS
                        - charge * ((ts - opened) // 900000 + 1),
                    )
                )
                streak = streak + 1 if trades[-1]["net_before_analytics"] < 0 else 0
                halted = halted or streak >= limits["losses"]
                mark = equity
                pos = None
            else:
                mark = equity + sign * qty * (b["c"] - entry)
        peak = max(peak, mark)
        drawdown = max(drawdown, (peak - mark) / peak * 100)
        daily_pause = daily_pause or mark <= day_equity * (
            1 - D(str(limits["daily_loss_pct"])) / 100
        )
        halted = halted or drawdown >= D(str(limits["drawdown_pct"]))
    return dict(
        limits=limits,
        start=test[0]["t"],
        end=test[-1]["t"] + 900000,
        trades=trades,
        skipped=skipped,
        net=equity - p.capital,
        drawdown_pct=drawdown,
        fees=fees,
        funding=funding,
        slippage=slip,
        spread=spread,
        analytics=p.hourly * p.days * 24,
    )


@router.post("/replay")
async def run(p: Replay, user=Depends(principal)):
    now = engine.now_ms(service.utcnow())
    try:
        rules, bars, hours, minutes = await asyncio.gather(
            market.rules(p.symbol),
            market.candles(p.symbol, "15m", p.days * 96 + 202),
            market.candles(p.symbol, "1h", p.days * 24 + 202),
            market.candles(p.symbol, "1m", 62),
        )
        if not rules:
            raise ValueError("Пара не поддерживается")
        with storage.connect() as conn:
            bot = robot.read(conn, user[0], p.template_mode)
        result = await asyncio.to_thread(
            replay, p, bars, hours, rules, now, bot["limits"] if bot else robot.DEFAULTS
        )
    except (ValueError, MarketError) as exc:
        raise HTTPException(422, "Недоступна полная история выбранной пары") from exc
    costs = economics(p)
    mins = [b for b in minutes if b["t"] + 60000 <= now][-60:]
    complete = (
        len(mins) == 60
        and now - mins[-1]["t"] < 120000
        and mins[-1]["t"] - mins[0]["t"] == 59 * 60000
    )
    result.update(
        costs=costs,
        moves=count_moves(mins, costs["break_even_pct"]) if complete else None,
    )
    data = engine.public(result)
    with storage.connect() as conn:
        rid = conn.execute(
            "INSERT INTO research_runs(user_id,params,result) VALUES(%s,%s,%s) RETURNING id",
            (user[0], p.model_dump_json(), json.dumps(data)),
        ).fetchone()[0]
    return {"id": rid, **data}


@router.get("/last")
def last(user=Depends(principal)):
    with storage.connect() as conn:
        row = conn.execute(
            "SELECT id,params,result FROM research_runs WHERE user_id=%s ORDER BY id DESC LIMIT 1",
            (user[0],),
        ).fetchone()
    return dict(id=row[0], params=row[1], **row[2]) if row else None


@router.get("/compare")
def compare(days: Annotated[int, Field(ge=1, le=365)] = 30, user=Depends(principal)):
    from datetime import timedelta

    since = service.utcnow() - timedelta(days=days)
    with storage.connect() as conn:
        data = []
        for mode in ("paper", "bybit_demo", "live"):
            if mode == "paper":
                rows = conn.execute(
                    """SELECT t.pnl_gross-t.fee_total,t.fee_total,d.reference_price,t.avg_entry,t.side
                    FROM trades t JOIN bot_decisions d ON d.trade_id=t.id WHERE t.user_id=%s AND t.managed_by='bot'
                    AND t.closed_at >= %s AND t.mode='paper'""",
                    (user[0], since),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT e.net_pnl,
                    CASE WHEN NOT EXISTS(SELECT FROM jsonb_array_elements(e.exits) x WHERE NULLIF(x->>'closeFee','') IS NULL)
                    THEN e.fees+(SELECT sum((x->>'closeFee')::numeric) FROM jsonb_array_elements(e.exits) x) END,
                    d.reference_price,e.avg_price,e.payload->>'side' FROM exchange_entries e
                    JOIN bot_decisions d ON d.id=e.decision_id JOIN bot_instances b ON b.id=e.bot_id
                    WHERE b.user_id=%s AND b.mode=%s AND e.state='closed' AND e.closed_at >= %s""",
                    (user[0], mode, since),
                ).fetchall()
            samples = conn.execute(
                """SELECT equity FROM equity_samples s JOIN bot_instances b ON b.id=s.bot_id
                  WHERE b.user_id=%s AND b.mode=%s AND bucket>=%s ORDER BY bucket""",
                (user[0], mode, since),
            ).fetchall()
            peak = dd = D(0)
            for (equity,) in samples:
                peak = max(peak, equity)
                if peak > 0:
                    dd = max(dd, (peak - equity) / peak * 100)
            slips = [
                (entry / ref - 1) * (1 if side == "Buy" else -1) * BPS
                for _, _, ref, entry, side in rows
                if ref
            ]
            data.append(
                dict(
                    mode=mode,
                    count=len(rows),
                    net=sum(r[0] for r in rows) if rows else None,
                    fees=sum(r[1] for r in rows)
                    if rows and all(r[1] is not None for r in rows)
                    else None,
                    slippage=sum(slips) / len(slips) if slips else None,
                    priced=len(slips),
                    drawdown=dd if len(samples) > 1 else None,
                )
            )
    return engine.public(data)


@router.get("/observer")
def observer(user=Depends(principal)):
    with storage.connect() as conn:
        rows = conn.execute(
            """WITH scored AS (
            SELECT f.*,o.result,EXISTS(SELECT FROM bot_decisions d JOIN bot_instances b ON b.id=d.bot_id
              WHERE b.user_id=%s AND d.scenario->>'id'=f.signal_id::text AND d.status='executed') traded
            FROM shadow_forecasts f JOIN signal_outcomes o ON o.signal_id=f.signal_id WHERE o.result IN ('tp','sl'))
            SELECT traded,count(*),avg((probability-(result='tp')::int)^2),avg((baseline-(result='tp')::int)^2)
            FROM scored GROUP BY traded""",
            (user[0],),
        ).fetchall()
        latest = conn.execute("""SELECT s.symbol,s.direction,f.probability,f.samples FROM shadow_forecasts f
             JOIN ai_signals s ON s.id=f.signal_id ORDER BY s.created_at DESC LIMIT 5""").fetchall()
    return engine.public(dict(groups=rows, latest=latest))


@router.get("/journal")
def journal(
    mode: Literal["paper", "bybit_demo", "live"] = "paper", user=Depends(principal)
):
    with storage.connect() as conn:
        if mode == "paper":
            rows = conn.execute(
                """SELECT t.symbol,t.side,t.opened_at,t.avg_entry,t.stop_loss,t.take_profit,s.rationale,
                t.close_reason,t.avg_exit,t.closed_at,t.pnl_gross-t.fee_total,t.partial_closes,t.adds FROM trades t
                LEFT JOIN ai_signals s ON s.id=t.signal_id WHERE t.user_id=%s AND t.mode='paper' AND t.managed_by='bot'
                ORDER BY t.opened_at DESC LIMIT 30""",
                (user[0],),
            ).fetchall()
            fields = (
                "symbol",
                "side",
                "opened",
                "entry",
                "sl",
                "tp",
                "why",
                "reason",
                "exit",
                "closed",
                "net",
                "partials",
                "adds",
            )
            return engine.public([dict(zip(fields, row)) for row in rows])
        rows = conn.execute(
            """SELECT e.symbol,e.payload->>'side',e.created_at,e.avg_price,e.payload->>'stopLoss',
            e.payload->>'takeProfit',s.rationale,e.closed_at,e.net_pnl,e.exits,e.decision_id FROM exchange_entries e
            JOIN bot_instances b ON b.id=e.bot_id JOIN bot_decisions d ON d.id=e.decision_id
            LEFT JOIN ai_signals s ON s.id::text=d.scenario->>'id'
            WHERE b.user_id=%s AND b.mode=%s AND e.filled>0 ORDER BY e.created_at DESC LIMIT 30""",
            (user[0], mode),
        ).fetchall()
        result = []
        for sym, side, opened, entry, sl, tp, why, closed, net, exits, did in rows:
            actions = conn.execute(
                "SELECT kind,amount,note FROM position_commands WHERE decision_id=%s ORDER BY created_at",
                (did,),
            ).fetchall()
            result.append(
                dict(
                    symbol=sym,
                    side=side,
                    opened=opened,
                    entry=entry,
                    sl=sl,
                    tp=tp,
                    why=why,
                    closed=closed,
                    net=net,
                    actions=actions,
                    fills=[
                        dict(
                            qty=x.get("closedSize"),
                            price=x.get("avgExitPrice"),
                            pnl=x.get("closedPnl"),
                            order=x.get("orderId"),
                        )
                        for x in exits
                    ],
                )
            )
        return engine.public(result)
