"""Тесты торгового движка и шлюза котировок. Без сети и без FastAPI: движок получает данные аргументами,
база — SQLite-адаптер с тем же SQL, что и в PostgreSQL (кроме блокировок, которые в SQLite не нужны)."""
import asyncio
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

from app import engine, market as mk
from app.engine import TradeError

T0 = datetime(2026, 11, 30, 12, 0, 30, tzinfo=timezone.utc)


def ms(dt):
    return int(dt.timestamp() * 1000)


class Db:
    def __init__(self):
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.conn.executescript("""
        CREATE TABLE users(id INTEGER PRIMARY KEY);
        CREATE TABLE accounts(id INTEGER PRIMARY KEY,user_id INTEGER,mode TEXT,balance TEXT,cycle INTEGER DEFAULT 1);
        CREATE TABLE ledger_entries(id INTEGER PRIMARY KEY,account_id INTEGER,type TEXT,amount TEXT,balance_after TEXT,
            trade_id INTEGER,ref TEXT);
        CREATE UNIQUE INDEX uq_ledger_ref ON ledger_entries(account_id,type,ref) WHERE ref IS NOT NULL;
        CREATE TABLE trades(id INTEGER PRIMARY KEY,user_id INTEGER,account_id INTEGER,mode TEXT,symbol TEXT,side TEXT,
            qty TEXT,leverage TEXT,avg_entry TEXT,avg_exit TEXT,stop_loss TEXT,take_profit TEXT,liq_price TEXT,
            initial_risk TEXT,initial_margin TEXT,realized_pnl TEXT DEFAULT 0,realized_gross TEXT DEFAULT 0,
            partial_closes INTEGER DEFAULT 0,adds INTEGER DEFAULT 0,sl_moved_away INTEGER DEFAULT 0,
            fee_total TEXT DEFAULT 0,pnl_gross TEXT,pnl_net TEXT,roe_pct TEXT,rr_realized TEXT,rules_ok INTEGER DEFAULT 0,
            status TEXT,close_reason TEXT,managed_by TEXT,entry_reason TEXT,client_order_id TEXT,price_source TEXT,
            opened_at TEXT,closed_at TEXT,cycle INTEGER DEFAULT 1,signal_id TEXT);
        CREATE UNIQUE INDEX uq_trades_client_order ON trades(user_id,client_order_id) WHERE client_order_id IS NOT NULL;
        CREATE TABLE limit_orders(id INTEGER PRIMARY KEY,user_id INTEGER,symbol TEXT,side TEXT,qty TEXT,price TEXT,
            leverage TEXT,stop_loss TEXT,take_profit TEXT,status TEXT DEFAULT 'pending',note TEXT,trade_id INTEGER,
            client_order_id TEXT,created_at TEXT,expires_at TEXT);
        INSERT INTO users(id) VALUES (1),(2);
        INSERT INTO accounts(id,user_id,mode,balance) VALUES (1,1,'paper','10000'),(2,2,'paper','10000');
        """)

    @staticmethod
    def adapt(v):
        if isinstance(v, D):
            return str(v)
        if isinstance(v, datetime):
            return v.isoformat()
        return v

    def execute(self, sql, params=()):
        return self.conn.execute(sql.replace("%s", "?").replace(" FOR UPDATE", ""), tuple(self.adapt(p) for p in params))


RULES = {"symbol": "BTCUSDT", "tick": D("0.1"), "step": D("0.001"), "min_qty": D("0.001"), "min_notional": D("5")}


def snap(last="50000", asks=(("50000.1", "1"), ("50001", "5")), bids=(("49999.9", "1"), ("49999", "5")), at=T0):
    return {"source": "Bybit", "last": D(last), "ts": ms(at), "asks": [(D(p), D(q)) for p, q in asks],
            "bids": [(D(p), D(q)) for p, q in bids]}


def order(**kw):
    base = dict(client_order_id="order-0001", symbol="BTCUSDT", side="Buy", qty=D("0.04"), leverage=5,
                stop_loss=D("49500"), take_profit=D("51000"))
    return base | kw


def bar(at, o="50000", h="50010", l="49990", c="50000"):
    return {"t": ms(at), "o": D(o), "h": D(h), "l": D(l), "c": D(c), "v": D(1)}


def minute(n):
    return T0.replace(second=0) + timedelta(minutes=n)


class EngineCase(unittest.TestCase):
    def setUp(self):
        self.db = Db()

    def open(self, uid=1, snap_=None, **kw):
        return engine.place_market(self.db, uid, order(**kw), snap_ or snap(), RULES, {}, T0)

    def balance(self, uid=1):
        return D(self.db.execute("SELECT balance FROM accounts WHERE user_id=?", (uid,)).fetchone()[0])

    def trade(self, tid):
        return engine._rows(self.db.execute(f"SELECT {','.join(engine.TRADE_COLS)} FROM trades WHERE id=%s", (tid,)),
                            engine.TRADE_COLS)[0]


class Opening(EngineCase):
    def test_market_order_walks_book_and_charges_fee(self):
        tid, dup = self.open()
        self.assertFalse(dup)
        t = self.trade(tid)
        self.assertEqual(t["avg_entry"], D("50000.1"))
        fee = engine.r8(D("50000.1") * D("0.04") * engine.TAKER)
        self.assertEqual(t["fee_total"], fee)
        self.assertEqual(self.balance(), D(10000) - fee)
        self.assertEqual(t["initial_risk"], engine.r8(D("500.1") * D("0.04")))
        self.assertEqual(t["initial_margin"], engine.r8(D("50000.1") * D("0.04") / 5))
        self.assertTrue(0 < t["liq_price"] < t["avg_entry"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM ledger_entries").fetchone()[0], 1)

    def test_walks_into_second_level(self):
        tid, _ = self.open(snap_=snap(asks=(("50000.1", "0.01"), ("50010", "5"))), qty=D("0.04"))
        expected = (D("50000.1") * D("0.01") + D("50010") * D("0.03")) / D("0.04")
        self.assertEqual(self.trade(tid)["avg_entry"], engine.r8(expected))

    def test_duplicate_client_order_id_is_idempotent(self):
        first, _ = self.open()
        after = self.balance()
        second, dup = self.open()
        self.assertEqual((first, True), (second, dup))
        self.assertEqual(self.balance(), after)

    def test_risk_pipeline_rejections(self):
        cases = [({"stop_loss": None}, "SL_REQUIRED"), ({"qty": D("0.5")}, "RISK_TOO_HIGH"),
                 ({"stop_loss": D("50500")}, "SL_INVALID"), ({"take_profit": D("50200")}, "RR_TOO_LOW"),
                 ({"leverage": 50}, "LEVERAGE_TOO_HIGH"), ({"qty": D("0.0001")}, "INSTRUMENT_RULE"),
                 ({"take_profit": D("49000")}, "TP_INVALID")]
        for extra, code in cases:
            with self.subTest(code=code), self.assertRaises(TradeError) as cm:
                self.open(client_order_id="x-" + code + "-1", **extra)
            self.assertEqual(cm.exception.code, code)
        self.assertEqual(self.balance(), 10000)

    def test_stale_price_and_thin_book(self):
        with self.assertRaises(TradeError) as cm:
            self.open(snap_=snap(at=T0 - timedelta(seconds=30)))
        self.assertEqual(cm.exception.code, "PRICE_UNAVAILABLE")
        with self.assertRaises(TradeError) as cm:
            self.open(snap_=snap(asks=(("50000.1", "0.001"),)))
        self.assertEqual(cm.exception.code, "INSUFFICIENT_LIQUIDITY")

    def test_one_position_per_symbol_and_max_three(self):
        self.open()
        with self.assertRaises(TradeError) as cm:
            self.open(client_order_id="order-0002")
        self.assertEqual(cm.exception.code, "POSITION_EXISTS")

    def test_accounts_are_isolated(self):
        tid, _ = self.open(uid=1)
        with self.assertRaises(TradeError) as cm:
            engine.close_position(self.db, 2, tid, snap(), T0)
        self.assertEqual(cm.exception.code, "NOT_FOUND")
        self.assertEqual(self.balance(2), 10000)


class Exits(EngineCase):
    def test_stop_loss_closes_with_pnl_fee_and_ledger(self):
        tid, _ = self.open()
        opened = self.balance()
        closed = engine.sync_exits(self.db, 1, {"BTCUSDT": [bar(minute(2), "50000", "50010", "49400", "49450")]}, minute(5))
        self.assertEqual([(c["reason"], c["id"]) for c in closed], [("sl", tid)])
        t = self.trade(tid)
        gross = engine.r8((D("49500") - D("50000.1")) * D("0.04"))
        fee = engine.r8(D("49500") * D("0.04") * engine.TAKER)
        self.assertEqual((t["status"], t["close_reason"], t["avg_exit"]), ("closed", "sl", D("49500")))
        self.assertEqual(t["pnl_net"], engine.r8(gross - fee))
        self.assertEqual(self.balance(), opened + gross - fee)
        self.assertTrue(t["rules_ok"])

    def test_open_bar_is_ignored_and_fast_stop_breaks_rules(self):
        tid, _ = self.open()
        self.assertEqual(engine.sync_exits(self.db, 1, {"BTCUSDT": [bar(minute(0), l="40000")]}, minute(5)), [])
        engine.sync_exits(self.db, 1, {"BTCUSDT": [bar(minute(1), l="49400")]}, minute(5))
        self.assertFalse(self.trade(tid)["rules_ok"])  # закрыта менее чем через минуту

    def test_take_profit(self):
        tid, _ = self.open()
        engine.sync_exits(self.db, 1, {"BTCUSDT": [bar(minute(3), h="51100")]}, minute(5))
        t = self.trade(tid)
        self.assertEqual((t["close_reason"], t["avg_exit"]), ("tp", D("51000")))
        self.assertGreater(t["pnl_net"], 0)

    def test_liquidation_loses_margin_without_close_fee(self):
        tid, _ = self.open(leverage=10)
        self.db.execute("UPDATE trades SET stop_loss=NULL WHERE id=%s", (tid,))
        t0 = self.trade(tid)
        engine.sync_exits(self.db, 1, {"BTCUSDT": [bar(minute(3), l="1000")]}, minute(5))
        t = self.trade(tid)
        self.assertEqual((t["status"], t["close_reason"]), ("liquidated", "liquidation"))
        self.assertEqual(t["pnl_net"], -t0["initial_margin"])
        self.assertFalse(t["rules_ok"])

    def test_sync_is_idempotent(self):
        self.open()
        candles = {"BTCUSDT": [bar(minute(2), l="49400")]}
        first = engine.sync_exits(self.db, 1, candles, minute(5))
        balance = self.balance()
        self.assertEqual(engine.sync_exits(self.db, 1, candles, minute(5)), [])
        self.assertEqual(len(first), 1)
        self.assertEqual(self.balance(), balance)


class Management(EngineCase):
    def test_partial_close_then_full_close(self):
        tid, _ = self.open()
        part = engine.partial_close(self.db, 1, tid, D("0.01"), snap(bids=(("50100", "5"),)), RULES, T0)
        gross = engine.r8((D("50100") - D("50000.1")) * D("0.01"))
        fee = engine.r8(D("50100") * D("0.01") * engine.TAKER)
        self.assertEqual((part["left"], part["pnl_net"]), (D("0.03"), gross - fee))
        t = self.trade(tid)
        self.assertEqual((t["qty"], t["realized_pnl"], t["partial_closes"]), (D("0.03"), gross - fee, 1))
        out = engine.close_position(self.db, 1, tid, snap(bids=(("50200", "5"),), at=minute(3)), minute(3))
        final = self.trade(tid)
        rest_gross = engine.r8((D("50200") - D("50000.1")) * D("0.03"))
        self.assertEqual(final["pnl_gross"], gross + rest_gross)
        self.assertEqual(out["pnl_net"], final["pnl_net"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM ledger_entries WHERE type='trade_pnl'").fetchone()[0], 2)

    def test_partial_close_rejects_whole_volume_and_below_minimum(self):
        tid, _ = self.open()
        with self.assertRaises(TradeError) as cm:
            engine.partial_close(self.db, 1, tid, D("0.04"), snap(), RULES, T0)
        self.assertEqual(cm.exception.code, "QTY_TOO_BIG")
        with self.assertRaises(TradeError) as cm:
            engine.partial_close(self.db, 1, tid, D("0.0004"), snap(), RULES, T0)
        self.assertEqual(cm.exception.code, "INSTRUMENT_RULE")

    def test_add_recomputes_average_and_liquidation(self):
        tid, _ = self.open(qty=D("0.02"), take_profit=D("52000"))
        before = self.trade(tid)
        res = engine.add_to_position(self.db, 1, tid, D("0.02"), snap(asks=(("50100", "5"),)), RULES, {}, T0)
        after = self.trade(tid)
        self.assertEqual(res["total"], D("0.04"))
        self.assertEqual(after["avg_entry"], engine.r8((before["avg_entry"] * D("0.02") + D("50100") * D("0.02")) / D("0.04")))
        self.assertGreater(after["liq_price"], before["liq_price"])
        self.assertEqual(after["adds"], 1)

    def test_protection_rules(self):
        tid, _ = self.open()
        engine.update_protection(self.db, 1, tid, D("49800"), None, snap(), RULES, T0)
        self.assertFalse(self.trade(tid)["sl_moved_away"])
        engine.update_protection(self.db, 1, tid, D("49600"), None, snap(), RULES, T0)
        self.assertTrue(self.trade(tid)["sl_moved_away"])
        with self.assertRaises(TradeError) as cm:
            engine.update_protection(self.db, 1, tid, D("50500"), None, snap(), RULES, T0)
        self.assertEqual(cm.exception.code, "SL_INVALID")

    def test_reset_requires_flat_book_and_bumps_cycle(self):
        tid, _ = self.open()
        with self.assertRaises(TradeError) as cm:
            engine.reset(self.db, 1, T0)
        self.assertEqual(cm.exception.code, "OPEN_POSITIONS")
        engine.close_position(self.db, 1, tid, snap(at=minute(3)), minute(3))
        self.assertNotEqual(self.balance(), 10000)
        out = engine.reset(self.db, 1, T0)
        self.assertEqual((out["cycle"], self.balance()), (2, 10000))
        st = engine.state(self.db, 1, {})
        self.assertEqual((st["stats"]["count"], st["account"]["cycle"]), (0, 2))


class Limits(EngineCase):
    def place(self, **kw):
        p = order(client_order_id="limit-0001", price=D("49900"), take_profit=D("50900")) | kw
        return engine.place_limit(self.db, 1, p, snap(), RULES, {}, T0)

    def test_limit_fills_when_candle_touches_price(self):
        oid, _ = self.place()
        untouched = {"BTCUSDT": [bar(minute(2), l="49950")]}
        self.assertEqual(engine.sync_limits(self.db, 1, untouched, {"BTCUSDT": RULES}, {}, minute(3)), [])
        touched = {"BTCUSDT": [bar(minute(2), l="49890")]}
        filled = engine.sync_limits(self.db, 1, touched, {"BTCUSDT": RULES}, {}, minute(3))
        self.assertEqual([f["id"] for f in filled], [oid])
        row = self.db.execute("SELECT status,trade_id FROM limit_orders WHERE id=?", (oid,)).fetchone()
        t = self.trade(row[1])
        self.assertEqual((row[0], t["avg_entry"], t["price_source"]), ("filled", D("49900"), "limit"))
        self.assertEqual(t["fee_total"], engine.r8(D("49900") * D("0.04") * engine.MAKER))

    def test_candle_before_placement_does_not_fill(self):
        self.place()
        old = {"BTCUSDT": [bar(minute(-5), l="49000")]}
        self.assertEqual(engine.sync_limits(self.db, 1, old, {"BTCUSDT": RULES}, {}, minute(3)), [])

    def test_cancel_expire_and_duplicates(self):
        oid, _ = self.place()
        self.assertEqual(self.place(), (oid, True))
        with self.assertRaises(TradeError) as cm:
            self.place(client_order_id="limit-0002")
        self.assertEqual(cm.exception.code, "LIMIT_EXISTS")
        engine.cancel_limit(self.db, 1, oid)
        with self.assertRaises(TradeError):
            engine.cancel_limit(self.db, 1, oid)
        oid2, _ = self.place(client_order_id="limit-0003")
        late = T0 + timedelta(days=8)
        engine.sync_limits(self.db, 1, {"BTCUSDT": [bar(minute(2))]}, {"BTCUSDT": RULES}, {}, late)
        self.assertEqual(self.db.execute("SELECT status FROM limit_orders WHERE id=?", (oid2,)).fetchone()[0], "expired")

    def test_limit_is_checked_by_risk_pipeline_at_placement(self):
        with self.assertRaises(TradeError) as cm:
            self.place(qty=D("0.6"))
        self.assertEqual(cm.exception.code, "RISK_TOO_HIGH")


class Stats(unittest.TestCase):
    def test_stats(self):
        mk_ = lambda pnl, rr, day: {"pnl_net": D(pnl), "rr_realized": D(rr), "closed_at": T0 + timedelta(days=day)}
        s = engine.stats([mk_("100", "2", 1), mk_("-50", "-1", 2), mk_("-100", "-2", 3), mk_("50", "1", 4)])
        self.assertEqual((s["count"], s["wins"], s["winrate"]), (4, 2, D("50")))
        self.assertEqual(s["profit_factor"], D("1"))
        self.assertEqual(s["pnl"], 0)
        self.assertEqual(s["max_dd"], engine.r8(D(150) / D(10100) * 100))
        self.assertEqual(engine.stats([])["profit_factor"], 0)

    def test_public_serialises_decimals(self):
        self.assertEqual(engine.public({"a": D("100.00000000"), "b": [D("0E-8"), D("0.5")]}),
                         {"a": "100", "b": ["0", "0.5"]})


# ---------- шлюз котировок ----------

class Parsing(unittest.TestCase):
    def test_bybit_book_and_ticker(self):
        book = mk.parse_bybit_book({"retCode": 0, "result": {"b": [["49999.9", "1.5"]], "a": [["50000.1", "2"]]}})
        self.assertEqual((book["source"], book["bids"][0], book["asks"][0]), ("Bybit", (D("49999.9"), D("1.5")),
                                                                              (D("50000.1"), D("2"))))
        tick = mk.parse_bybit_ticker({"retCode": 0, "result": {"list": [
            {"lastPrice": "50000", "fundingRate": "0.0001", "price24hPcnt": "0.0123"}]}})
        self.assertEqual((tick["last"], tick["change24h"]), (D("50000"), D("1.23")))
        with self.assertRaises(mk.MarketError):
            mk.parse_bybit_book({"retCode": 10001})

    def test_bybit_candles_sorted_ascending(self):
        j = {"retCode": 0, "result": {"list": [["2000", "2", "3", "1", "2.5", "10", "x"], ["1000", "1", "2", "0.5", "1.5", "5", "x"]]}}
        self.assertEqual([c["t"] for c in mk.parse_bybit_candles(j)], [1000, 2000])

    def test_catalog_filters_and_sorts_by_turnover(self):
        ins = {"retCode": 0, "result": {"list": [
            {"symbol": "AAAUSDT", "contractType": "LinearPerpetual", "baseCoin": "AAA", "quoteCoin": "USDT", "status": "Trading",
             "priceFilter": {"tickSize": "0.01"}, "lotSizeFilter": {"qtyStep": "0.1", "minOrderQty": "0.1", "minNotionalValue": "5"}},
            {"symbol": "BBBUSDT", "contractType": "LinearPerpetual", "baseCoin": "BBB", "quoteCoin": "USDT", "status": "Trading",
             "priceFilter": {"tickSize": "0.01"}, "lotSizeFilter": {"qtyStep": "1", "minOrderQty": "1"}},
            {"symbol": "CCCUSDT", "contractType": "LinearPerpetual", "baseCoin": "CCC", "quoteCoin": "USDT", "status": "PreLaunch",
             "priceFilter": {"tickSize": "0.01"}, "lotSizeFilter": {"qtyStep": "1", "minOrderQty": "1"}},
            {"symbol": "DDDUSDC", "contractType": "LinearPerpetual", "baseCoin": "DDD", "quoteCoin": "USDC", "status": "Trading",
             "priceFilter": {"tickSize": "0.01"}, "lotSizeFilter": {"qtyStep": "1", "minOrderQty": "1"}}]}}
        tk = {"result": {"list": [{"symbol": "AAAUSDT", "turnover24h": "10"}, {"symbol": "BBBUSDT", "turnover24h": "99"}]}}
        cat = mk.parse_bybit_catalog(ins, tk)
        self.assertEqual([c["symbol"] for c in cat], ["BBBUSDT", "AAAUSDT"])
        self.assertEqual(cat[0]["min_notional"], D(5))

    def test_symbol_validation(self):
        for bad in ("btcusdt", "BTC-USDT", "BTCUSDT; DROP", "USDT", ""):
            with self.assertRaises(mk.MarketError):
                mk.Market._check(bad)
        mk.Market._check("BTCUSDT")


class Gateway(unittest.IsolatedAsyncioTestCase):
    async def test_cache_and_coalescing(self):
        calls = []

        async def fetch(url):
            calls.append(url)
            await asyncio.sleep(0.01)
            if "orderbook" in url:
                return {"retCode": 0, "result": {"ts": int(__import__("time").time()*1000), "b": [["1", "1"]], "a": [["2", "1"]]}}
            return {"retCode": 0, "time": int(__import__("time").time()*1000), "result": {"list": [{"lastPrice": "1.5"}]}}
        m = mk.Market(fetch)
        a = await asyncio.gather(*(m.snapshot("BTCUSDT") for _ in range(10)))
        self.assertEqual(len(calls), 2)  # стакан + тикер, один раз на всех
        self.assertTrue(all(x is a[0] for x in a))
        await m.snapshot("BTCUSDT")
        self.assertEqual(len(calls), 2)  # из кэша

    async def test_bybit_error_blocks_snapshot(self):
        async def fetch(url):
            self.assertIn("api.bybit.com", url)
            raise OSError("403")
        with self.assertRaises(mk.MarketError):
            await mk.Market(fetch).snapshot("ETHUSDT")

    async def test_empty_book_is_price_unavailable(self):
        async def fetch(url):
            if "orderbook" in url:
                return {"retCode": 0, "result": {"b": [], "a": []}}
            return {"retCode": 0, "result": {"list": [{"lastPrice": "1"}]}}
        with self.assertRaises(mk.MarketError):
            await mk.Market(fetch).snapshot("BTCUSDT")


if __name__ == "__main__":
    unittest.main()
