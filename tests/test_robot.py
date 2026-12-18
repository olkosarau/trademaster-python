"""Integration suite in per-test PostgreSQL schemas. Enable with TM_TEST_ROBOT_PG=1."""

import asyncio
import os
import unittest
from datetime import timedelta
from decimal import Decimal as D
from unittest.mock import patch
from uuid import uuid4

import httpx
from app import engine, radar, robot, service, storage, worker
from app.api import app
from app.cabinet import principal


@unittest.skipUnless(os.getenv("TM_TEST_ROBOT_PG") == "1", "requires PostgreSQL")
class RobotFlow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from alembic import command
        from alembic.config import Config

        schema = "test_robot_" + uuid4().hex
        with storage.connect() as conn:
            conn.execute("CREATE SCHEMA " + schema)

        def drop():
            with storage.connect() as conn:
                conn.execute("DROP SCHEMA " + schema + " CASCADE")

        self.addCleanup(drop)
        self.enterContext(patch.dict(os.environ, PGOPTIONS=f"-c search_path={schema}"))
        command.upgrade(Config("alembic.ini"), "head")
        with storage.connect() as conn:
            self.uid = conn.execute(
                "INSERT INTO users DEFAULT VALUES RETURNING id"
            ).fetchone()[0]
            storage.ensure_paper(conn, self.uid)
        app.dependency_overrides[principal] = lambda: (self.uid,)
        self.addCleanup(app.dependency_overrides.pop, principal)
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test/api/v1/"
        )
        self.addAsyncCleanup(self.http.aclose)
        self.now = service.utcnow()
        self.enterContext(patch.object(service, "utcnow", lambda: self.now))
        self.price = D(100)
        self.enterContext(patch.object(robot.market, "snapshot", self.snap))
        self.enterContext(patch.object(robot.market, "rules", self.rules))
        self.enterContext(patch.object(robot.market, "candles", self.bars))
        self.signal()

    def signal(self, direction="long"):
        with storage.connect() as conn:
            radar.store(
                conn,
                dict(
                    symbol="BTCUSDT",
                    direction=direction,
                    score=85,
                    entry=D(100),
                    entry_low=D(98),
                    entry_high=D(102),
                    sl=D(99 if direction == "long" else 101),
                    tp=D(104 if direction == "long" else 96),
                    rr=D(4),
                    reasons=["test"],
                    invalidation="-",
                    features={},
                ),
                self.now,
            )

    async def snap(self, symbol):
        return dict(
            ts=engine.now_ms(self.now),
            source="Bybit",
            last=self.price,
            bids=[(self.price, D(1000))],
            asks=[(self.price, D(1000))],
        )

    async def rules(self, symbol):
        return dict(step=D(".01"), tick=D(".01"), min_qty=D(".01"), min_notional=D(5))

    async def bars(self, *args):
        return [
            dict(
                t=engine.now_ms(self.now) // 60000 * 60000,
                o=self.price,
                h=self.price,
                l=self.price,
                c=self.price,
            )
        ]

    async def post(self, path, body=None, expected=200):
        response = await self.http.post("robot/" + path, json=body)
        self.assertEqual(response.status_code, expected, response.text)

    async def state(self):
        response = await self.http.get("robot")
        response.raise_for_status()
        return response.json()

    async def tick(self, twice=False):
        self.now += timedelta(seconds=10)
        await asyncio.gather(*(worker.tick() for _ in range(2 if twice else 1)))

    async def test_confirmation_two_workers_and_close(self):
        await self.post("start")
        await self.tick(True)
        decision = (await self.state())["decisions"][0]
        self.assertEqual(decision["status"], "proposed")
        path = f"decisions/{decision['id']}/accept"
        await self.post(path)
        await self.post(path, expected=409)
        await self.tick(True)
        with storage.connect() as conn:
            trades = engine.open_trades(conn, self.uid)
            self.assertEqual(len(trades), 1)
            self.assertEqual(trades[0]["qty"], D(decision["scenario"]["qty"]))
            self.assertEqual(trades[0]["managed_by"], "bot")
        await self.post("kill")
        self.price = D(105)
        self.now += timedelta(minutes=2)
        await self.tick()
        with storage.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT status,close_reason FROM trades").fetchall(),
                [("closed", "tp")],
            )
        self.assertEqual((await self.state())["status"], "halted")

    async def test_expiry_tenant_and_kill(self):
        await self.post("start")
        await self.tick()
        decision = (await self.state())["decisions"][0]
        path = f"decisions/{decision['id']}/accept"
        with storage.connect() as conn:
            other = conn.execute(
                "INSERT INTO users DEFAULT VALUES RETURNING id"
            ).fetchone()[0]
            storage.ensure_paper(conn, other)
        app.dependency_overrides[principal] = lambda: (other,)
        await self.post(path, expected=404)
        app.dependency_overrides[principal] = lambda: (self.uid,)
        # Keep heartbeat healthy throughout the five-minute TTL.
        for _ in range(30):
            await self.tick()
        await self.post(path, expected=409)
        self.assertIn(
            "expired", [d["status"] for d in (await self.state())["decisions"]]
        )
        await self.post("kill")
        await self.post("start", expected=409)
        await self.post("reset")
        self.assertEqual((await self.state())["status"], "stopped")

    async def test_confirmation_then_stop(self):
        await self.post("start")
        await self.tick()
        decision = (await self.state())["decisions"][0]
        await self.post(f"decisions/{decision['id']}/accept")
        await self.post("stop")
        await self.tick()
        self.assertEqual((await self.state())["decisions"][0]["status"], "blocked")
        with storage.connect() as conn:
            self.assertFalse(engine.open_trades(conn, self.uid))

    async def test_short_loss_streak(self):
        with storage.connect() as conn:
            conn.execute("UPDATE ai_signals SET status='expired'")
        self.signal("short")
        await self.post("start", {"control": "auto", "losses": 1})
        await self.tick()
        with storage.connect() as conn:
            self.assertEqual(engine.open_trades(conn, self.uid)[0]["side"], "Sell")
        self.price = D(102)
        self.now += timedelta(seconds=65)
        await self.tick()
        self.assertEqual((await self.state())["halt_reason"], "Серия убытков")

    async def test_daily_pause_rollover_and_peak(self):
        await self.post("start")
        await self.tick()
        with storage.connect() as conn:
            conn.execute("UPDATE accounts SET balance=9750")
        await self.tick()
        self.assertEqual((await self.state())["status"], "paused")
        await self.post("start", expected=409)
        self.now += timedelta(days=1)
        await self.tick()
        self.assertEqual((await self.state())["status"], "running")
        with storage.connect() as conn:
            conn.execute("UPDATE accounts SET balance=9150")
        await self.tick()
        self.assertEqual((await self.state())["halt_reason"], "Максимальная просадка")

    async def test_missing_heartbeat(self):
        await self.post("start", {"control": "auto"})
        self.now += timedelta(minutes=2)
        await self.tick()
        self.assertEqual((await self.state())["halt_reason"], "Потеря связи с воркером")

    async def test_changed_price_rechecked(self):
        await self.post("start")
        await self.tick()
        decision = (await self.state())["decisions"][0]
        await self.post(f"decisions/{decision['id']}/accept")
        self.price = D(110)
        await self.tick()
        self.assertEqual((await self.state())["decisions"][0]["status"], "blocked")

    async def test_market_unavailable(self):
        from app.market import MarketError

        async def offline(symbol):
            raise MarketError("403")

        await self.post("start", {"control": "auto"})
        with patch.object(robot.market, "snapshot", offline):
            await self.tick()
        self.assertEqual((await self.state())["status"], "halted")

    async def test_daily_trade_count_survives_restart(self):
        await self.post("start", {"control": "auto", "daily_trades": 1})
        await self.tick()
        with storage.connect() as conn:
            acc = engine.lock_account(conn, self.uid)
            trade = engine.open_trades(conn, self.uid)[0]
            engine.close_trade(conn, acc, trade, D(101), "manual", self.now)
            conn.execute("UPDATE ai_signals SET status='expired'")
        self.signal()
        await self.post("stop")
        await self.post("start")
        await self.tick()
        self.assertIn("лимит сделок", (await self.state())["decisions"][0]["reason"])
        with storage.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0], 1
            )

    async def test_reject_proposal(self):
        await self.post("start")
        await self.tick()
        proposal = (await self.state())["decisions"][0]
        await self.post(f"decisions/{proposal['id']}/reject")
        await self.tick()
        with storage.connect() as conn:
            self.assertFalse(engine.open_trades(conn, self.uid))
        await self.post(f"decisions/{proposal['id']}/accept", expected=409)


class RobotLimits(unittest.TestCase):
    def setUp(self):
        self.pf = dict(equity=D(10000), available=D(10000), open_risk=D(0), rows=[])
        self.sig = dict(
            symbol="BTCUSDT",
            direction="long",
            entry_low=99,
            entry_high=101,
            stop_loss=99,
            take_profit=104,
        )
        self.rules = dict(
            tick=D(".01"), step=D(".001"), min_qty=D(".001"), min_notional=D(5)
        )
        self.snap = dict(asks=[(D(100), D(1000))])
        self.pending = []

    def plan(self, **kw):
        return robot.order_plan(
            self.sig, robot.DEFAULTS, self.pf, self.pending, self.rules, self.snap, **kw
        )

    def test_quantity_accounts_for_fees(self):
        qty = self.plan()["qty"]
        self.assertLessEqual(qty * (1 + D(199) * engine.TAKER), 50)
        self.assertGreater((qty + D(".001")) * (1 + D(199) * engine.TAKER), 50)

    def test_fixed_quantity_cannot_exceed_aggregate_risk(self):
        self.pf["open_risk"] = D(295)
        with self.assertRaisesRegex(engine.TradeError, "RISK_TOO_HIGH"):
            self.plan(fixed="10")

    def test_pending_order_reserves_capacity(self):
        self.pending = [
            dict(
                symbol="ETHUSDT", price=D(100), qty=D(100), stop_loss=D(99), leverage=1
            )
        ]
        with self.assertRaisesRegex(engine.TradeError, "RISK_TOO_HIGH"):
            self.plan()
        self.pf["rows"] = [dict(symbol="SOLUSDT")]
        with self.assertRaisesRegex(engine.TradeError, "MAX_POSITIONS"):
            self.plan()
