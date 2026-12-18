import asyncio
import hashlib
import hmac
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx
from app import bybit_private, exchange, robot, service, storage
from tests import test_robot


class Signature(unittest.TestCase):
    def test_wire_signature_and_isolated_hosts(self):
        for mode, host in bybit_private.HOST.items():
            for post in (True, False):

                def send(method, url, headers, content, **options):
                    self.assertTrue(url.startswith(host + "/v5/"))
                    raw = content.decode() if post else url.split("?")[1]
                    expected = hmac.new(
                        b"sec", ("1000key5000" + raw).encode(), hashlib.sha256
                    ).hexdigest()
                    self.assertEqual(headers["X-BAPI-SIGN"], expected)
                    return httpx.Response(
                        200,
                        request=httpx.Request(method, url),
                        json={"retCode": 0, "result": {"ok": True}},
                    )

                with patch("time.time", return_value=1), patch("httpx.request", send):
                    self.assertTrue(
                        bybit_private.Client(mode, "key", "sec").request(
                            "/v5/example", {"cursor": "x +/"}, post=post
                        )["ok"]
                    )


class FakeBybit:
    def __init__(self):
        self.payload = None
        self.calls = 0
        self.timeout = False
        self.closed = False
        self.partial = False
        self.wrong_sl = False

    def request(self, path, params=None, post=False):
        if path.endswith("query-api"):
            return dict(
                userID=42,
                permissions={"Wallet": [], "ContractTrade": ["Order"]},
                readOnly=0,
                ips=["1.2.3.4"],
                deadlineDay=-2,
            )
        if path.endswith("account/info"):
            return {"marginMode": "ISOLATED_MARGIN"}
        if path.endswith("wallet-balance"):
            coin = dict(
                coin="USDT",
                equity="10000",
                walletBalance="10000",
                totalPositionIM="0",
                totalOrderIM="0",
                locked="0",
                bonus="0",
            )
            return {"list": [{"coin": [coin]}]}
        if path.endswith("set-leverage"):
            return {}
        if path.endswith("order/create"):
            self.calls += 1
            self.payload = params
            if self.timeout:
                raise bybit_private.ExchangeError("Timeout")
            return {"orderId": "ex-1", "orderLinkId": params["orderLinkId"]}
        raise AssertionError(path)

    def pages(self, path, **query):
        p = self.payload
        if not p:
            return []
        qty = "1" if self.partial else p["qty"]
        if path.endswith("position/list"):
            if self.closed:
                return []
            return [
                dict(
                    size=qty,
                    side=p["side"],
                    positionIdx=0,
                    symbol=p["symbol"],
                    stopLoss="0" if self.wrong_sl else p["stopLoss"],
                    takeProfit=p["takeProfit"],
                    avgPrice=p["price"],
                    liqPrice="60",
                )
            ]
        if path.endswith("realtime") and "orderLinkId" not in query:
            return []
        if path.endswith(("realtime", "history")):
            return [
                dict(
                    **p,
                    orderStatus="Cancelled" if self.partial else "Filled",
                    cumExecQty=qty,
                    orderId="ex-1",
                )
            ]
        if path.endswith("execution/list"):
            return [
                dict(
                    orderId="ex-1",
                    execId="f1",
                    execQty=qty,
                    execPrice=p["price"],
                    execFee="0.09",
                    execType="Trade",
                )
            ]
        if path.endswith("closed-pnl"):
            return [
                dict(
                    orderId="exit",
                    side="Sell",
                    closedSize=qty,
                    updatedTime=str(query["endTime"]),
                    closedPnl="-1.85",
                )
            ]
        raise AssertionError(path)


@unittest.skipUnless(os.getenv("TM_TEST_ROBOT_PG") == "1", "requires PostgreSQL")
class ExchangeFlow(unittest.IsolatedAsyncioTestCase):
    signal = test_robot.RobotFlow.signal
    snap = test_robot.RobotFlow.snap
    rules = test_robot.RobotFlow.rules
    bars = test_robot.RobotFlow.bars
    post = test_robot.RobotFlow.post

    async def asyncSetUp(self):
        await test_robot.RobotFlow.asyncSetUp(self)
        self.client = FakeBybit()
        self.kid = uuid4()
        self.enterContext(
            patch("app.robot_api.credentials", return_value=(self.kid, self.client))
        )
        self.enterContext(
            patch("app.exchange.credentials", return_value=(self.kid, self.client))
        )

    async def start(self, mode="bybit_demo", control="auto", **kw):
        await self.post(
            "start?mode=" + mode, dict(acknowledge=mode, control=control, **kw)
        )

    async def tick(self, mode="bybit_demo"):
        from datetime import timedelta

        self.now += timedelta(seconds=10)
        await exchange.tick(self.uid, mode)

    async def state(self, mode="bybit_demo"):
        return (await self.http.get("robot?mode=" + mode)).json()

    async def test_confirmation_explicit_mode_and_partial_fill_close(self):
        await self.post("start?mode=bybit_demo", {"acknowledge": "live"}, expected=422)
        await self.start(control="auto_confirm")
        await self.tick()
        d = (await self.state())["decisions"][0]
        self.assertEqual(d["status"], "proposed")
        await self.post(f"decisions/{d['id']}/accept?mode=bybit_demo")
        self.client.partial = True
        await asyncio.gather(self.tick(), self.tick())
        self.assertEqual(self.client.calls, 1)
        self.assertEqual(float(self.client.payload["stopLoss"]), 99)
        await self.tick()
        row = (await self.state())["exchange_history"][0]
        self.assertEqual((row["state"], float(row["filled"])), ("open", 1))
        await self.post("stop?mode=bybit_demo")
        self.client.closed = True
        await self.tick()
        row = (await self.state())["exchange_history"][0]
        self.assertEqual((row["state"], float(row["net_pnl"])), ("closed", -1.85))

    async def test_timeout_does_not_duplicate_submission(self):
        await self.start()
        self.client.timeout = True
        await self.tick()
        self.assertEqual((await self.state())["status"], "halted")
        await self.tick()
        self.assertEqual((await self.state())["exchange_history"][0]["state"], "open")
        self.assertEqual(self.client.calls, 1)
        with storage.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0], 0
            )

    async def test_protection_mismatch_and_mode_exclusion(self):
        await self.start()
        await self.post("start?mode=paper", expected=409)
        await self.tick()
        self.client.wrong_sl = True
        await self.tick()
        self.assertEqual((await self.state())["status"], "halted")

    async def test_absent_order_recovery_requires_exchange_evidence(self):
        from datetime import timedelta

        self.client.timeout = True
        await self.start()
        await self.tick()
        d = (await self.state())["exchange_history"][0]["decision_id"]
        url = f"entries/{d}/resolve?mode=bybit_demo"
        await self.post(url, expected=409)
        self.now += timedelta(minutes=6)
        await self.post(url, expected=409)
        self.client.payload = (
            None  # simulate crash before HTTP submission reached Bybit
        )
        await self.post(url)
        self.assertEqual(
            (await self.state())["exchange_history"][0]["state"], "cancelled"
        )
        self.assertEqual(self.client.calls, 1)

    async def test_live_requires_owner_and_trials(self):
        await self.post("start?mode=live", {"acknowledge": "live"}, expected=409)
        with storage.connect() as conn:
            conn.execute("UPDATE users SET telegram_id=42 WHERE id=%s", (self.uid,))
        self.enterContext(patch.dict(os.environ, LIVE_OWNER_TELEGRAM_ID="42"))
        await self.post(
            "start?mode=live",
            {"acknowledge": "live", "backtest_reviewed": True},
            expected=409,
        )
        await self.start()
        await self.tick()
        self.client.closed = True
        await self.tick()
        await self.post("stop?mode=bybit_demo")
        with storage.connect() as conn:
            from app import engine

            acc = engine.lock_account(conn, self.uid)
            order = dict(
                client_order_id="paper-trial",
                symbol="BTCUSDT",
                side="Buy",
                qty=1,
                leverage=2,
                stop_loss=99,
                take_profit=104,
                entry_reason="bot",
                managed_by="bot",
            )
            engine.place_market(
                conn,
                self.uid,
                order,
                await self.snap("BTCUSDT"),
                await self.rules("BTCUSDT"),
                {},
                self.now,
            )
            engine.close_trade(
                conn,
                acc,
                engine.open_trades(conn, self.uid)[0],
                self.price,
                "manual",
                self.now,
            )
        await self.post("start?mode=live", {"acknowledge": "live"}, expected=409)
        self.client.closed = False
        self.client.payload = None
        await self.start("live", backtest_reviewed=True)
        await self.tick("live")
        self.assertEqual(self.client.calls, 2)
        self.assertEqual(
            (await self.state("live"))["exchange_history"][0]["state"], "accepted"
        )
