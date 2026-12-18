"""Фоновый воркер: раз в несколько секунд проверяет SL/TP/ликвидации и лимитные заявки всех пользователей.
Работает независимо от того, открыт ли кабинет. Запуск: python -m app.worker"""
import asyncio
import logging
import os
import time

from . import position_ops, exchange, radar, robot, service
from .market import MarketError

INTERVAL = float(os.getenv("WORKER_INTERVAL", "10"))
RADAR_INTERVAL = float(os.getenv("RADAR_INTERVAL", "60"))
PARALLEL = 4
HEARTBEAT = "/tmp/worker.alive"
log = logging.getLogger("trademaster.worker")


async def one(uid, gate):
    async with gate:
        try:
            try:
                result = await service.sync_user(uid)
            except MarketError:
                result = {"closed": [], "filled": [], "market_ok": False}
            if result.get("market_ok", True):
                await robot.tick_user(uid)
            else:
                job = await asyncio.to_thread(robot.prepare, uid)
                if job:
                    await asyncio.to_thread(robot.evaluate, uid, job[0], {}, None, None, "Нет данных для сверки позиций")
            if result["closed"] or result["filled"]:
                log.info("user %s: closed=%s filled=%s", uid, len(result["closed"]), len(result["filled"]))
        except Exception as exc:  # один пользователь не должен останавливать остальных
            log.warning("user %s sync failed: %s", uid, type(exc).__name__)


async def tick():
    uids = await asyncio.to_thread(service.active_user_ids)
    gate = asyncio.Semaphore(PARALLEL)
    await asyncio.gather(*(one(uid, gate) for uid in uids))


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    log.info("worker started, interval %.0fs", INTERVAL)
    async def scan_loop():
        while True:
            try:
                await radar.tick(service.utcnow())
            except Exception:
                log.exception("radar failed")
            await asyncio.sleep(RADAR_INTERVAL)

    async def exchange_loop():
        gate=asyncio.Semaphore(PARALLEL)
        async def execute(uid,mode):
            async with gate:
                try:
                    await position_ops.tick(uid,mode)
                    await exchange.tick(uid,mode)
                except Exception:
                    log.exception("exchange worker failed for user %s in %s",uid,mode)
        while True:
            try:
                jobs=await asyncio.to_thread(exchange.jobs)
                await asyncio.gather(*(execute(*job) for job in jobs))
            except Exception:
                log.exception("exchange scheduler failed")
            await asyncio.sleep(INTERVAL)

    exchange_task = asyncio.create_task(exchange_loop())
    radar_task = asyncio.create_task(scan_loop())
    while not radar_task.done() and not exchange_task.done():
        started = time.monotonic()
        try:
            await tick()
            with open(HEARTBEAT, "w") as f:
                f.write(str(time.time()))
        except Exception as exc:
            log.error("tick failed: %s", type(exc).__name__)
        await asyncio.sleep(max(1.0, INTERVAL - (time.monotonic() - started)))


if __name__ == "__main__":
    asyncio.run(main())
