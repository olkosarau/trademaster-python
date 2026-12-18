"""Скринер сигналов: признаки → сценарий. Все числа считает код, языковая модель их не видит и не меняет.

Индикаторы (EMA, RSI, ATR) считаются во float: это подсказки. Цены сценария (вход, стоп, тейк) округляются
до шага цены инструмента в Decimal, и любая заявка по сигналу всё равно проходит полную проверку риска
в торговом движке. Индикаторы считаются только по ЗАКРЫТЫМ свечам, поэтому сигнал не мигает внутри бара.
"""
from decimal import Decimal as D

from .engine import r8, tick_round

MIN_RR = D("1.5")
MIN_HISTORY_15M, MIN_HISTORY_1H = 120, 60


def ema(vals, period):
    k = 2 / (period + 1)
    out, e = [], vals[0]
    for i, v in enumerate(vals):
        e = v if i == 0 else v * k + e * (1 - k)
        out.append(e)
    return out


def rsi(vals, period=14):
    gain = loss = 0.0
    for i in range(1, period + 1):
        d = vals[i] - vals[i - 1]
        if d >= 0:
            gain += d
        else:
            loss -= d
    gain /= period
    loss /= period
    for i in range(period + 1, len(vals)):
        d = vals[i] - vals[i - 1]
        gain = (gain * (period - 1) + max(d, 0)) / period
        loss = (loss * (period - 1) + max(-d, 0)) / period
    return 100.0 if loss == 0 else 100 - 100 / (1 + gain / loss)


def atr(bars, period=14):
    tr = [bars[0]["h"] - bars[0]["l"]] + [
        max(b["h"] - b["l"], abs(b["h"] - bars[i]["c"]), abs(b["l"] - bars[i]["c"])) for i, b in enumerate(bars[1:])]
    a = sum(tr[1:period + 1]) / period
    for x in tr[period + 1:]:
        a = (a * (period - 1) + x) / period
    return a


def trend_of(closes):
    e20, e50, last = ema(closes, 20)[-1], ema(closes, 50)[-1], closes[-1]
    if e20 > e50 and last > e50:
        return 1
    if e20 < e50 and last < e50:
        return -1
    return 0


def closed_only(candles, interval_ms, now_ms):
    """Отбрасывает формирующуюся свечу."""
    return [c for c in candles if c["t"] + interval_ms <= now_ms]


def as_floats(candles):
    return [{k: (float(v) if k != "t" else v) for k, v in c.items()} for c in candles]


def valid(sig):
    long = sig["direction"] == "long"
    sides = (sig["sl"] < sig["entry"] < sig["tp"]) if long else (sig["sl"] > sig["entry"] > sig["tp"])
    return sides and sig["rr"] >= MIN_RR and 0 <= sig["score"] <= 100


def scan(symbol, tick, c15, c1h, now_ms, rr=2.0):
    """Возвращает {"symbol", "signal": dict|None, "why": str|None}. tick — шаг цены (Decimal)."""
    def none(why):
        return {"symbol": symbol, "signal": None, "why": why}

    c15 = as_floats(closed_only(c15, 900_000, now_ms))
    c1h = as_floats(closed_only(c1h, 3_600_000, now_ms))
    if len(c15) < MIN_HISTORY_15M or len(c1h) < MIN_HISTORY_1H:
        return none("Недостаточно истории свечей")
    if now_ms - c15[-1]["t"] >= 1_800_000 or now_ms - c1h[-1]["t"] >= 7_200_000:
        return none("Устаревшие свечи Bybit")
    closes = [c["c"] for c in c15]
    last = closes[-1]
    t15 = trend_of(closes)
    if not t15:
        return none("Тренд 15m не выражен (EMA20/EMA50 не выстроены)")
    t1h = trend_of([c["c"] for c in c1h])
    e200 = ema(closes, 200)[-1]
    r = rsi(closes)
    a = atr(c15)
    if a <= 0 or last <= 0:
        return none("Нет волатильности")
    atr_pct = a / last * 100
    vols = [c["v"] for c in c15[-21:-1]]
    mean = sum(vols) / len(vols)
    sd = (sum((v - mean) ** 2 for v in vols) / len(vols)) ** 0.5 or 1.0
    vol_z = (c15[-1]["v"] - mean) / sd
    long = t15 > 0
    score = 30
    reasons = [f"Тренд 15m {'вверх' if long else 'вниз'}: EMA20 {'выше' if long else 'ниже'} EMA50"]
    if t1h == t15:
        score += 25
        reasons.append("Тренд 1h совпадает с 15m")
    else:
        reasons.append("Тренд 1h не подтверждает — осторожно")
    if (last > e200) if long else (last < e200):
        score += 10
        reasons.append(f"Цена {'выше' if long else 'ниже'} EMA200")
    if (40 < r < 62) if long else (38 < r < 60):
        score += 15
        reasons.append(f"RSI {r:.0f} — откат без перегрева")
    if 0.15 < atr_pct < 2.5:
        score += 10
        reasons.append(f"Волатильность ATR {atr_pct:.2f}% в рабочем диапазоне")
    if vol_z > 1:
        score += 10
        reasons.append(f"Объём выше нормы (z={vol_z:.1f})")
    recent = c15[-12:]
    swing = min(c["l"] for c in recent) if long else max(c["h"] for c in recent)
    sl_raw = swing - 0.5 * a if long else swing + 0.5 * a
    dist = abs(last - sl_raw)
    if dist < 0.5 * a or dist > 3 * a:
        return none("Стоп за свингом вне диапазона 0.5–3 ATR — сценарий отброшен")
    q = lambda x: tick_round(D(repr(x)), tick)
    entry = q(last)
    sl = q(sl_raw)
    tp = q(last + rr * dist if long else last - rr * dist)
    if entry == sl:
        return none("Стоп совпал с входом после округления")
    sig = {"symbol": symbol, "direction": "long" if long else "short", "score": min(100, score), "entry": entry,
           "entry_low": q(last - 0.25 * a), "entry_high": q(last + 0.25 * a), "sl": sl, "tp": tp,
           "rr": r8(abs(tp - entry) / abs(entry - sl)), "reasons": reasons,
           "invalidation": f"Закрытие 15m {'ниже' if long else 'выше'} {sl} отменяет сценарий",
           "features": {"rsi": round(r, 2), "atr_pct": round(atr_pct, 3), "vol_z": round(vol_z, 2),
                        "t15": t15, "t1h": t1h, "bar_t": c15[-1]["t"]}}
    return {"symbol": symbol, "signal": sig if valid(sig) else None, "why": None if valid(sig) else "Не прошёл валидацию"}
