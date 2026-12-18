import os
import unittest
from datetime import timedelta
from decimal import Decimal as D
from unittest.mock import patch
from uuid import uuid4

from app import engine, position_ops, research, storage, telegram_ops
from tests import test_exchange, test_robot


class Costs(unittest.TestCase):
    def test_roundtrip(self):
        p = research.Replay(
            notional=1000,
            fee_bps=5,
            spread_bps=2,
            slip_bps=1,
            funding_8h_bps=8,
            trades_hour=2,
            input_tokens_hour=1000000,
            input_per_million=2,
        )
        c = research.economics(p)
        self.assertEqual(c["total"], D("2.5"))
        self.assertEqual(c["break_even_pct"], D(".25"))
        self.assertEqual(
            research.count_moves(
                [dict(o=D(100), c=D(x)) for x in ("100", "101", "100")], D(".25")
            ),
            2,
        )

    def test_replay_closed_bars_and_costs(self):
        def bars(n, dt):
            return [
                dict(t=i * dt, o=D(100), h=D(101), l=D(98), c=D(100), v=D(3))
                for i in range(n)
            ]

        now = 400 * 3600000
        data = bars(1600, 900000)
        p = research.Replay(
            days=1,
            fee_bps=0,
            spread_bps=0,
            slip_bps=0,
            funding_8h_bps=0,
            analytics_hour=1,
        )

        def scan(sym, tick, m, h, t):
            self.assertLessEqual(m[-1]["t"] + 900000, t)
            self.assertLessEqual(h[-1]["t"] + 3600000, t)
            return {
                "signal": dict(
                    score=80,
                    direction="long",
                    sl=D(99),
                    tp=D(103),
                    entry_low=D(99),
                    entry_high=D(101),
                    reasons=["test"],
                )
            }

        with patch("app.signals.scan", scan):
            r = research.replay(
                p,
                data,
                bars(400, 3600000),
                dict(tick=D(1), step=D(1), min_qty=D(1), min_notional=D(1)),
                now,
            )
        self.assertEqual(len(r["trades"]), 4)
        self.assertEqual(r["analytics"], 24)
        self.assertEqual(r["net"], -64)


@unittest.skipUnless(os.getenv("TM_TEST_ROBOT_PG") == "1", "requires PostgreSQL")
class Operations(unittest.IsolatedAsyncioTestCase):
    signal = test_robot.RobotFlow.signal
    rules = test_robot.RobotFlow.rules
    snap = test_robot.RobotFlow.snap
    bars = test_robot.RobotFlow.bars
    post = test_robot.RobotFlow.post
    tick = test_exchange.ExchangeFlow.tick
    state = test_exchange.ExchangeFlow.state
    start = test_exchange.ExchangeFlow.start

    async def asyncSetUp(self):
        await test_exchange.ExchangeFlow.asyncSetUp(self)
        self.enterContext(
            patch("app.position_ops.credentials", return_value=(self.kid, self.client))
        )

    async def test_private_callback_and_actual_result(self):
        token = "fake"
        self.enterContext(patch.dict(os.environ, TELEGRAM_BOT_TOKEN=token))
        with storage.connect() as conn:
            conn.execute("UPDATE users SET telegram_id=42 WHERE id=%s", (self.uid,))
        await self.start(control="auto_confirm")
        await self.tick()
        messages = []

        def telegram(t, method, body):
            messages.append((method, body))
            return {}

        with patch("app.providers.telegram", telegram):
            self.assertTrue(telegram_ops.deliver_one(token))
            card = messages[-1][1]
            data = card["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

            def click(who):
                return telegram_ops.callback(
                    dict(
                        callback_query=dict(
                            id="q",
                            data=data,
                            message={"chat": {"type": "private", "id": who}},
                            **{"from": {"id": who}},
                        )
                    ),
                    telegram_ops.secret(token),
                )

            click(43)
            self.assertEqual((await self.state())["decisions"][0]["status"], "proposed")
            click(42)
            click(42)
            await self.tick()
            await self.tick()
            self.assertEqual(self.client.calls, 1)
            while telegram_ops.deliver_one(token):
                pass
            self.assertTrue(any("исполнил" in x.get("text", "") for _, x in messages))
            await self.post("kill?mode=bybit_demo")
            self.assertTrue(telegram_ops.deliver_one(token))
            self.assertIn("остановка", messages[-1][1]["text"])
        self.assertEqual((await self.http.get("research/compare")).status_code, 200)
        self.assertEqual((await self.http.get("research/observer")).status_code, 200)

    async def test_reduce_stop_and_close(self):
        await self.start()
        await self.tick()
        await self.tick()
        e = (await self.state())["exchange_history"][0]
        qty = D(str(e["filled"]))
        self.assertGreater(qty, 2)
        remaining = qty
        sl = D(99)
        reduced = {}
        original = self.client.pages

        def pages(path, **params):
            if path.endswith("position/list"):
                return (
                    [
                        dict(
                            size=str(remaining),
                            side="Buy",
                            positionIdx=0,
                            markPrice="101",
                            stopLoss=str(sl),
                            takeProfit="104",
                        )
                    ]
                    if remaining
                    else []
                )
            if params.get("orderLinkId") in reduced:
                return [
                    dict(
                        symbol="BTCUSDT",
                        orderLinkId=params["orderLinkId"],
                        orderStatus="Filled",
                        cumExecQty=str(reduced[params["orderLinkId"]]),
                    )
                ]
            return original(path, **params)

        def request(path, p, post):
            nonlocal remaining, sl
            if path.endswith("trading-stop"):
                sl = D(p["stopLoss"])
            else:
                self.assertTrue(p["reduceOnly"])
                self.assertEqual(p["side"], "Sell")
                reduced[p["orderLinkId"]] = D(p["qty"])
                remaining -= D(p["qty"])
            return {}

        with (
            patch.object(self.client, "pages", pages),
            patch.object(self.client, "request", request),
        ):
            for kind, amt in (
                ("stop", "100"),
                ("partial", "1"),
                ("close", str(qty - 1)),
            ):
                body = dict(
                    mode="bybit_demo",
                    symbol="BTCUSDT",
                    kind=kind,
                    amount=amt,
                    expected=str(remaining),
                    request_id=str(uuid4()),
                )
                url = f"positions/{e['decision_id']}/commands"
                self.assertEqual(
                    (await self.http.post(url, json=body)).status_code, 200
                )
                self.assertEqual(
                    (await self.http.post(url, json=body)).status_code, 200
                )
                await position_ops.tick(self.uid, "bybit_demo")
                await position_ops.tick(self.uid, "bybit_demo")
                with storage.connect() as conn:
                    self.assertEqual(
                        conn.execute(
                            "SELECT state FROM position_commands WHERE id=%s",
                            (body["request_id"],),
                        ).fetchone()[0],
                        "done",
                    )
                    conn.execute(
                        "UPDATE exchange_entries SET remaining=%s WHERE decision_id=%s",
                        (remaining, e["decision_id"]),
                    )
            self.assertEqual(remaining, 0)
            self.assertEqual(sl, 100)
