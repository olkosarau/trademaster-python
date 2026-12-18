"""Метрики торговли по закрытым сделкам. Чистые функции без доступа к БД."""
from decimal import Decimal

ZERO = Decimal(0)


def compute(trades, base=None):
    """trades: [{'pnl': Decimal, 'risk': Decimal|None}], упорядочены по времени закрытия.
    base — стартовый капитал для расчёта просадки в процентах (None — от пика накопленного результата)."""
    pnls = [Decimal(t["pnl"]) for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gross_profit, gross_loss = sum(wins, ZERO), -sum(losses, ZERO)
    avg_win = gross_profit / len(wins) if wins else None
    avg_loss = gross_loss / len(losses) if losses else None
    multiples = [Decimal(t["pnl"]) / Decimal(t["risk"]) for t in trades if t.get("risk") and Decimal(t["risk"]) > 0]
    start = Decimal(base) if base else ZERO
    equity, peak, drawdown, drawdown_pct = start, start, ZERO, None
    streak = worst_streak = 0
    for p in pnls:
        equity += p
        peak = max(peak, equity)
        if peak - equity > drawdown:
            drawdown = peak - equity
            drawdown_pct = drawdown / peak * 100 if peak > 0 else None
        streak = streak + 1 if p < 0 else 0
        worst_streak = max(worst_streak, streak)
    count = len(pnls)
    return {
        "trades": count,
        "wins": len(wins),
        "losses": len(losses),
        "winrate": Decimal(len(wins)) / count * 100 if count else None,
        "net_pnl": sum(pnls, ZERO),
        "gross_profit": gross_profit,
        "gross_loss": gross_loss,
        "profit_factor": gross_profit / gross_loss if gross_loss else None,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "rr": avg_win / avg_loss if avg_win is not None and avg_loss else None,
        "avg_r": sum(multiples, ZERO) / len(multiples) if multiples else None,
        "expectancy": sum(pnls, ZERO) / count if count else None,
        "max_drawdown": drawdown,
        "max_drawdown_pct": drawdown_pct,
        "max_losing_streak": worst_streak,
        "best": max(pnls) if pnls else None,
        "worst": min(pnls) if pnls else None,
    }


def rounded(metrics, places=2):
    """Для JSON: Decimal → строка с округлением, None остаётся None. profit_factor без убытков помечается отдельно."""
    q = Decimal(1).scaleb(-places)
    out = {k: (str(v.quantize(q)) if isinstance(v, Decimal) else v) for k, v in metrics.items()}
    out["profit_factor_infinite"] = metrics["profit_factor"] is None and metrics["gross_profit"] > 0
    return out


def load_trades(conn, uid, mode):
    """Закрытые сделки пользователя в среде. Paper — таблица trades, Demo/Live — записи биржевого робота."""
    if mode == "paper":
        rows = conn.execute("""SELECT COALESCE(pnl_net,pnl_gross-fee_total,0),initial_risk FROM trades
            WHERE user_id=%s AND mode='paper' AND status IN ('closed','liquidated') AND closed_at IS NOT NULL
            ORDER BY closed_at,id""", (uid,)).fetchall()
        return [{"pnl": r[0], "risk": r[1]} for r in rows]
    rows = conn.execute("""SELECT COALESCE(e.net_pnl,0),
            abs(e.avg_price-(e.payload->>'stopLoss')::numeric)*e.filled
        FROM exchange_entries e JOIN bot_instances b ON b.id=e.bot_id
        WHERE b.user_id=%s AND b.mode=%s AND e.state='closed' AND e.net_pnl IS NOT NULL
        ORDER BY e.closed_at,e.decision_id""", (uid, mode)).fetchall()
    return [{"pnl": r[0], "risk": r[1]} for r in rows]
