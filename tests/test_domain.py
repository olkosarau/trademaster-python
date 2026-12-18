import unittest
from dataclasses import replace
from decimal import Decimal as D

from app.exits import Candle, Exit, find_exit
from app.risk import Order, Rules, Portfolio, rejection, size_from_risk, round_tick, liquidation_price


class ExitWalk(unittest.TestCase):
    @staticmethod
    def bar(t, opening=100, high=101, low=99):
        return Candle(t, D(opening), D(high), D(low))

    def buy(self, bars, **kw):
        spec = dict(side="Buy", opened_ms=30_000, stop=D(95), target=D(110), liquidation=D(80))
        return find_exit(bars, **(spec | kw))

    def test_open_bar(self):
        self.assertIsNone(self.buy([self.bar(0, low=90)]))

    def test_exact_boundary(self):
        self.assertEqual(self.buy([self.bar(0, low=90)], opened_ms=0), Exit("sl", D(95), 0))

    def test_target_first(self):
        self.assertEqual(self.buy([self.bar(60000, high=111), self.bar(120000, low=92)]),
                         Exit("tp", D(110), 60000))

    def test_stop_first_unsorted(self):
        self.assertEqual(self.buy([self.bar(120000, high=111), self.bar(60000, low=92)]),
                         Exit("sl", D(95), 60000))

    def test_same_bar_adverse_first(self):
        self.assertEqual(self.buy([self.bar(60000, high=112, low=70)]), Exit("sl", D(95), 60000))

    def test_buy_gap(self):
        self.assertEqual(self.buy([self.bar(60000, 92, 93, 90)]), Exit("sl", D(92), 60000))

    def test_liquidation(self):
        self.assertEqual(self.buy([self.bar(60000, low=79)], stop=None), Exit("liquidation", D(80), 60000))

    def test_short(self):
        for bar, reason, price in [(self.bar(60000, high=106), "sl", 105),
                                   (self.bar(60000, low=89), "tp", 90),
                                   (self.bar(60000, 108, 109, 107), "sl", 108)]:
            with self.subTest(bar=bar):
                self.assertEqual(find_exit([bar], "Sell", 30000, D(105), D(90), D(120)),
                                 Exit(reason, D(price), 60000))

    def test_fifteen_minutes(self):
        self.assertEqual(self.buy([self.bar(0, low=90), self.bar(900000, low=94)],
                                  opened_ms=420000, interval_ms=900000), Exit("sl", D(95), 900000))


class Risk(unittest.TestCase):
    order = Order("Buy", D(100), D(10), D(95), D(110), 3)
    rules = Rules(D(".1"), D(".01"), D(".01"), D(5), D(".005"))
    portfolio = Portfolio(D(10000), D(10000), D(0), 0)

    def test_accept_and_boundaries(self):
        self.assertIsNone(rejection(self.order, self.rules, self.portfolio))
        o = replace(self.order, target=D("107.5"), qty=D(40))
        self.assertIsNone(rejection(o, self.rules, replace(self.portfolio, open_risk=D(400))))
        self.assertIsNone(rejection(replace(self.order, side="Sell", stop=D(105), target=D(90)),
                                    self.rules, self.portfolio))

    def test_order_rejections(self):
        for fields, code in [
            (dict(entry=D(0)), "PRICE_UNAVAILABLE"), (dict(qty=D(".001")), "INSTRUMENT_RULE"),
            (dict(qty=D(".02")), "INSTRUMENT_RULE"), (dict(qty=D("1.001")), "INSTRUMENT_RULE"),
            (dict(entry=D("100.01")), "INSTRUMENT_RULE"), (dict(stop=None), "SL_REQUIRED"),
            (dict(stop=D(101)), "SL_INVALID"), (dict(target=D(99)), "TP_INVALID"),
            (dict(target=D(107)), "RR_TOO_LOW"), (dict(leverage=11), "LEVERAGE_TOO_HIGH"),
            (dict(qty=D("40.01")), "RISK_TOO_HIGH"),
            (dict(stop=D(90), target=D(120), leverage=10), "SL_BEYOND_LIQUIDATION")
        ]:
            with self.subTest(fields=fields):
                self.assertEqual(rejection(replace(self.order, **fields), self.rules, self.portfolio), code)

    def test_portfolio_rejections(self):
        for fields, code in [(dict(open_risk=D(551)), "TOTAL_RISK_TOO_HIGH"),
                             (dict(available=D(333)), "INSUFFICIENT_MARGIN"),
                             (dict(open_positions=3), "MAX_POSITIONS")]:
            with self.subTest(fields=fields):
                self.assertEqual(rejection(self.order, self.rules, replace(self.portfolio, **fields)), code)

    def test_decimal_math(self):
        self.assertEqual(round_tick(D("0.125"), D(".05")), D(".15"))
        self.assertEqual(size_from_risk(D(1000), D(".5"), D(100), D(97), D(".1")), D("1.6"))
        self.assertEqual(size_from_risk(D(1000), D(1), D(10), D(10), D(".1")), 0)
        self.assertEqual(liquidation_price(replace(self.order, leverage=5), D(".005")), D("80.5"))


class Orderbook(unittest.TestCase):
    def test_weighted_and_partial_level(self):
        from app.orderbook import fill_market
        avg, fills = fill_market([(D("100"), D("0.1")), (D("101"), D("0.8"))], D("0.4"))
        self.assertEqual(avg, D("100.75"))
        self.assertEqual(fills, [(D(100), D(".1")), (D(101), D(".3"))])

    def test_insufficient_depth(self):
        from app.orderbook import fill_market
        with self.assertRaisesRegex(ValueError, "INSUFFICIENT_LIQUIDITY"):
            fill_market([(D("100"), D("0.1"))], D("0.10000001"))

    def test_invalid_inputs(self):
        from app.orderbook import fill_market
        for levels, qty in [([], D(0)), ([(D(100), D(-1))], D(1))]:
            with self.assertRaises(ValueError):
                fill_market(levels, qty)
