"""Учебные сценарии симулятора: генерация синтетических свечей и честная проверка сделки пользователя."""
import random
from decimal import Decimal

BEFORE, AFTER, STEP = 60, 40, 900
START = 1_700_000_000

# (seed, сложность, дрейф до, [(свечей, дрейф, волатильность)...] после, подсказка)
SCENARIOS = [
    (11, 1, 0.0012, [(40, 0.0010, 0.004)], "Тренд вверх продолжился. Лонг с тейком хотя бы 1,5 R и стопом под последним минимумом давал хороший результат."),
    (12, 1, -0.0012, [(40, -0.0010, 0.004)], "Тренд вниз продолжился. Шорт по тренду — самое простое направление для новичка."),
    (13, 2, 0.0, [(40, 0.0, 0.004)], "Диапазон: цена ходила между уровнями. Входы в середине диапазона дают плохой R/R, лучше работать от границ."),
    (14, 2, 0.0014, [(12, -0.0020, 0.004), (28, 0.0016, 0.004)], "После роста был откат, затем продолжение. Слишком тесный стоп выбивало откатом."),
    (15, 3, 0.0010, [(10, 0.0022, 0.003), (30, -0.0021, 0.004)], "Ложный пробой: рост быстро сменился падением. Стоп-лосс обязателен, особенно после резкого импульса."),
    (16, 3, 0.0, [(40, 0.0, 0.009)], "Высокая волатильность без направления. Широкий стоп и малый объём — единственный способ пережить такой рынок."),
    (17, 3, -0.0014, [(15, -0.0006, 0.004), (25, 0.0020, 0.004)], "Падение закончилось разворотом. Шорт без тейка и стопа мог превратиться в большой убыток."),
    (18, 2, 0.0003, [(8, -0.0090, 0.004), (32, 0.0030, 0.004)], "Резкий обвал и быстрое восстановление. Шорт после обвала оказался поздним входом."),
]


def candles(rnd, price, count, drift, vol, start_index):
    out = []
    for i in range(count):
        o = price
        c = o * (1 + drift + rnd.gauss(0, vol))
        h = max(o, c) * (1 + abs(rnd.gauss(0, vol / 3)))
        low = min(o, c) * (1 - abs(rnd.gauss(0, vol / 3)))
        out.append({"t": START + (start_index + i) * STEP, "o": round(o, 2), "h": round(h, 2),
                    "l": round(low, 2), "c": round(c, 2)})
        price = round(c, 2)
    return out


def build(seed, drift_before, segments):
    rnd = random.Random(seed)
    before = candles(rnd, 100.0, BEFORE, drift_before, 0.004, 0)
    after, price, index = [], before[-1]["c"], BEFORE
    for count, drift, vol in segments:
        part = candles(rnd, price, count, drift, vol, index)
        after += part
        price, index = part[-1]["c"], index + count
    return before, after


def D(x):
    return Decimal(str(x))


def simulate(side, sl, tp, after):
    """Сделка открывается по цене открытия первой свечи после графика. При касании стопа и тейка в одной свече
    засчитывается стоп (консервативно). Возвращает словарь с результатом, выходом и оценкой."""
    if side not in ("Buy", "Sell"):
        raise ValueError("Сторона должна быть Buy или Sell")
    entry = D(after[0]["o"])
    sl, tp = D(sl), (D(tp) if tp is not None else None)
    long = side == "Buy"
    if (long and sl >= entry) or (not long and sl <= entry):
        raise ValueError("Стоп-лосс должен быть на стороне убытка относительно цены входа")
    if tp is not None and ((long and tp <= entry) or (not long and tp >= entry)):
        raise ValueError("Тейк-профит должен быть на стороне прибыли относительно цены входа")
    risk = abs(entry - sl)
    result, exit_price, index = "open", D(after[-1]["c"]), len(after) - 1
    for i, c in enumerate(after):
        hi, lo = D(c["h"]), D(c["l"])
        hit_sl = lo <= sl if long else hi >= sl
        hit_tp = tp is not None and (hi >= tp if long else lo <= tp)
        if hit_sl:
            result, exit_price, index = "sl", sl, i
            break
        if hit_tp:
            result, exit_price, index = "tp", tp, i
            break
    pnl = (exit_price - entry) if long else (entry - exit_price)
    rr = (pnl / risk).quantize(Decimal("0.001"))
    planned = (abs(tp - entry) / risk) if tp is not None else Decimal(0)
    points = 30
    points += 25 if planned >= Decimal("1.5") else (10 if tp is not None else 0)
    points += 25 if Decimal("0.3") <= risk / entry * 100 <= 5 else 0
    points += 20 if rr > 0 else 0
    return {"entry": entry, "result": result, "exit": exit_price, "index": index, "rr": rr,
            "planned_rr": planned.quantize(Decimal("0.01")), "score": points}
