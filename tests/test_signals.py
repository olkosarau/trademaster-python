"""Тесты скринера и радара: индикаторы, сценарии, сохранение, исходы. Без сети и без FastAPI."""
import math
import unittest
from datetime import timedelta
from decimal import Decimal as D

from app import engine, radar, signals
from tests.test_engine import RULES, T0, Db, order, snap

M15, H1 = 900_000, 3_600_000
TICK = D("0.01")


class SigDb(Db):
    def __init__(self):
        super().__init__()
        self.conn.executescript("""
        CREATE TABLE ai_signals(id TEXT PRIMARY KEY,symbol TEXT,direction TEXT,score INTEGER,entry_low TEXT,entry_high TEXT,
            stop_loss TEXT,take_profit TEXT,risk_reward TEXT,rationale TEXT,invalidation TEXT,features TEXT,
            status TEXT,expires_at TEXT,created_at TEXT);
        CREATE TABLE signal_outcomes(signal_id TEXT PRIMARY KEY,result TEXT,mfe_pct TEXT,mae_pct TEXT,resolved_at TEXT);
        """)


def series(n, step_ms, end_ms, f, spread=0.3):
    """n свечей, последняя начинается в end_ms - step_ms (то есть уже закрыта к end_ms)."""
    out = []
    for i in range(n):
        c = f(i)
        prev = f(i - 1) if i else c
        out.append({"t": end_ms - (n - i) * step_ms, "o": D(repr(prev)), "h": D(repr(max(c, prev) + spread)),
                    "l": D(repr(min(c, prev) - spread)), "c": D(repr(c)), "v": D(repr(100 + 10 * math.sin(i)))})
    return out


NOW = (1_800_000_000_000 // H1) * H1 + 60_000  # чуть позже закрытия часовой свечи
UP = lambda i: 100 + 0.05 * i + 0.4 * math.sin(i / 3)
DOWN = lambda i: 200 - 0.05 * i + 0.4 * math.sin(i / 3)


class Indicators(unittest.TestCase):
    def test_rsi_ema_atr(self):
        self.assertEqual(signals.rsi([float(i) for i in range(40)]), 100.0)
        self.assertLess(signals.rsi([float(40 - i) for i in range(40)]), 1)
        self.assertEqual(signals.ema([5.0] * 30, 20), [5.0] * 30)
        bars = [{"h": 11.0, "l": 9.0, "c": 10.0} for _ in range(30)]
        self.assertAlmostEqual(signals.atr(bars), 2.0)

    def test_trend(self):
        self.assertEqual(signals.trend_of([UP(i) for i in range(200)]), 1)
        self.assertEqual(signals.trend_of([DOWN(i) for i in range(200)]), -1)
        self.assertEqual(signals.trend_of([100.0] * 200), 0)


class Scanner(unittest.TestCase):
    def scan(self, f15, f1h=None, **kw):
        c15 = series(200, M15, NOW, f15)
        c1h = series(100, H1, NOW, f1h or f15)
        return signals.scan("BTCUSDT", TICK, c15, c1h, NOW, **kw)

    def test_uptrend_gives_valid_long(self):
        res = self.scan(UP, lambda i: 100 + 0.2 * i)
        sig = res["signal"]
        self.assertIsNotNone(sig, res["why"])
        self.assertEqual(sig["direction"], "long")
        self.assertTrue(sig["sl"] < sig["entry"] < sig["tp"])
        self.assertGreaterEqual(sig["rr"], D("1.5"))
        self.assertGreaterEqual(sig["score"], 55)
        for key in ("entry", "sl", "tp", "entry_low", "entry_high"):
            self.assertEqual(sig[key] % TICK, 0, key)
        self.assertTrue(sig["entry_low"] < sig["entry"] < sig["entry_high"])
        self.assertIn("Тренд 1h совпадает с 15m", sig["reasons"])
        self.assertIn(str(sig["sl"]), sig["invalidation"])

    def test_downtrend_gives_valid_short(self):
        sig = self.scan(DOWN, lambda i: 300 - 0.2 * i)["signal"]
        self.assertEqual(sig["direction"], "short")
        self.assertTrue(sig["tp"] < sig["entry"] < sig["sl"])

    def test_disagreeing_hour_trend_lowers_score(self):
        agree = self.scan(UP, lambda i: 100 + 0.2 * i)["signal"]["score"]
        against = self.scan(UP, lambda i: 300 - 0.2 * i)["signal"]["score"]
        self.assertEqual(agree - against, 25)

    def test_flat_market_has_no_signal(self):
        res = self.scan(lambda i: 100.0)
        self.assertIsNone(res["signal"])
        self.assertIn("Тренд", res["why"])

    def test_short_history_is_rejected(self):
        res = signals.scan("X", TICK, series(50, M15, NOW, UP), series(100, H1, NOW, UP), NOW)
        self.assertIn("Недостаточно", res["why"])

    def test_forming_candle_is_ignored(self):
        base = series(200, M15, NOW, UP)
        forming = {"t": NOW - 300_000, "o": D(1), "h": D(1000000), "l": D(1), "c": D(1), "v": D(1)}
        c1h = series(100, H1, NOW, lambda i: 100 + 0.2 * i)
        a = signals.scan("X", TICK, base, c1h, NOW)
        b = signals.scan("X", TICK, base + [forming], c1h, NOW)
        self.assertEqual(a["signal"], b["signal"])

    def test_validation_rejects_wrong_sides_and_low_rr(self):
        good = {"direction": "long", "sl": D(99), "entry": D(100), "tp": D(102), "rr": D(2), "score": 70}
        self.assertTrue(signals.valid(good))
        self.assertFalse(signals.valid({**good, "sl": D(101)}))
        self.assertFalse(signals.valid({**good, "rr": D("1.2")}))
        self.assertFalse(signals.valid({**good, "direction": "short"}))


def make_signal(symbol="BTCUSDT", direction="long", score=70, entry="100", sl="99", tp="102"):
    e, s, t = D(entry), D(sl), D(tp)
    return {"symbol": symbol, "direction": direction, "score": score, "entry": e, "entry_low": e - D("0.2"),
            "entry_high": e + D("0.2"), "sl": s, "tp": t, "rr": engine.r8(abs(t - e) / abs(e - s)),
            "reasons": ["Тренд 15m вверх", "RSI 50"], "invalidation": "Закрытие 15m ниже 99 отменяет сценарий",
            "features": {"rsi": 50.0, "t15": 1}}


def minute_bar(n, o="100", h="100.5", l="99.5", c="100"):
    return {"t": engine.to_ms(T0.replace(second=0)) + n * 60_000, "o": D(o), "h": D(h), "l": D(l), "c": D(c), "v": D(1)}


class Radar(unittest.TestCase):
    def setUp(self):
        self.db = SigDb()

    def active(self):
        return self.db.execute(f"SELECT {','.join(radar.SIGNAL_COLS)} FROM ai_signals WHERE status='active'").fetchall()

    def test_store_lists_and_keeps_exact_entry(self):
        sid = radar.store(self.db, make_signal(), T0)
        [item] = radar.list_active(self.db, T0)
        self.assertEqual((item["id"], item["entry"], item["stop_loss"], item["take_profit"], item["rr"]),
                         (sid, D("100"), D("99"), D("102"), D("2")))
        self.assertEqual(item["reasons"], ["Тренд 15m вверх", "RSI 50"])
        self.assertEqual(radar.list_active(self.db, T0 + timedelta(hours=5)), [])

    def test_one_active_signal_per_symbol(self):
        self.assertIsNotNone(radar.store(self.db, make_signal(), T0))
        self.assertIsNone(radar.store(self.db, make_signal(), T0))
        self.assertIsNone(radar.store(self.db, make_signal(direction="short", sl="101", tp="98"), T0))
        self.assertIsNotNone(radar.store(self.db, make_signal(symbol="ETHUSDT"), T0))

    def test_take_profit_outcome_and_excursions(self):
        radar.store(self.db, make_signal(), T0)
        bars = [minute_bar(1, l="99.4", h="100.8"), minute_bar(2, h="102.5", l="100")]
        [row] = self.active()
        self.assertEqual(radar.resolve(self.db, row, bars, T0 + timedelta(minutes=5)), "tp")
        out = self.db.execute("SELECT result,mfe_pct,mae_pct FROM signal_outcomes").fetchone()
        self.assertEqual((out[0], D(out[1]), D(out[2])), ("tp", D("2.5"), D("0.6")))
        self.assertEqual(self.active(), [])
        radar.resolve(self.db, row, bars, T0 + timedelta(minutes=6))  # повторная проверка не дублирует исход
        self.assertEqual(self.db.execute("SELECT count(*) FROM signal_outcomes").fetchone()[0], 1)

    def test_stop_first_when_both_touched_in_one_bar(self):
        radar.store(self.db, make_signal(), T0)
        [row] = self.active()
        self.assertEqual(radar.resolve(self.db, row, [minute_bar(1, h="103", l="98.5")], T0 + timedelta(minutes=5)), "sl")

    def test_bar_before_creation_is_ignored_and_open_signal_waits(self):
        radar.store(self.db, make_signal(), T0)
        [row] = self.active()
        early = minute_bar(-3, l="90", h="120")
        self.assertIsNone(radar.resolve(self.db, row, [early, minute_bar(1)], T0 + timedelta(minutes=5)))
        self.assertEqual(len(self.active()), 1)

    def test_expiry(self):
        radar.store(self.db, make_signal(), T0)
        [row] = self.active()
        self.assertEqual(radar.resolve(self.db, row, [minute_bar(1)], T0 + timedelta(hours=4, minutes=1)), "expired")

    def test_stats_hit_rate_counts_only_decided(self):
        for i, (res, hit) in enumerate([("tp", 0), ("tp", 0), ("sl", 0), ("expired", 0)]):
            self.db.execute("INSERT INTO signal_outcomes(signal_id,result) VALUES (%s,%s)", (f"s{i}", res))
        s = radar.stats(self.db)
        self.assertEqual((s["resolved"], s["tp"], s["sl"], s["expired"]), (4, 2, 1, 1))
        self.assertEqual(s["hit_rate"], engine.r8(D(200) / 3))
        self.db.execute("DELETE FROM signal_outcomes")
        self.assertIsNone(radar.stats(self.db)["hit_rate"])

    def test_cooldown_blocks_symbol_after_resolution(self):
        radar.store(self.db, make_signal(), T0)
        self.assertEqual(radar.blocked_symbols(self.db, T0 + timedelta(minutes=10)), {"BTCUSDT"})
        [row] = self.active()
        radar.resolve(self.db, row, [minute_bar(1, h="103")], T0 + timedelta(minutes=10))
        self.assertEqual(radar.blocked_symbols(self.db, T0 + timedelta(minutes=30)), {"BTCUSDT"})
        self.assertEqual(radar.blocked_symbols(self.db, T0 + timedelta(hours=2)), set())

    def test_exists_validates_identifier(self):
        sid = radar.store(self.db, make_signal(), T0)
        self.assertTrue(radar.exists(self.db, sid))
        self.assertFalse(radar.exists(self.db, "not-a-uuid"))
        self.assertFalse(radar.exists(self.db, "00000000-0000-4000-8000-000000000000"))

    def test_trade_keeps_signal_link(self):
        sid = radar.store(self.db, make_signal(), T0)
        tid, _ = engine.place_market(self.db, 1, order() | {"signal_id": sid, "entry_reason": "ai_signal"},
                                     snap(), RULES, {}, T0)
        row = self.db.execute("SELECT signal_id,entry_reason FROM trades WHERE id=?", (tid,)).fetchone()
        self.assertEqual(tuple(row), (sid, "ai_signal"))


if __name__ == "__main__":
    unittest.main()
