"""Единый шлюз рыночных данных. Браузер к бирже не ходит никогда.

Торговые данные поступают только из Bybit V5.

Нагрузка на биржу ограничена: короткий кэш, склейка одновременных одинаковых запросов и общий
плавный лимитер запросов. Все числа — Decimal, из строк биржи, без float.
"""
import asyncio
import re
import time
from decimal import Decimal as D, InvalidOperation

SYMBOL_RE = re.compile(r"^[A-Z0-9]{3,20}USDT$")
INTERVALS = {"1m": ("1", "1m"), "5m": ("5", "5m"), "15m": ("15", "15m"), "1h": ("60", "1H"), "4h": ("240", "4H")}
INTERVAL_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000, "4h": 14_400_000}
TTL = {"snapshot": 1.2, "candles": 8.0, "catalog": 600.0}
MIN_GAP = 0.03  # не больше ~33 запросов в секунду на процесс
MAX_CACHE = 400

class MarketError(Exception):
    pass


def num(value):
    try:
        out = D(str(value))
    except (InvalidOperation, ValueError):
        raise MarketError("bad number") from None
    if not out.is_finite():
        raise MarketError("bad number")
    return out


def pairs(rows):
    return [(num(p), num(q)) for p, q in rows]


# ---------- разбор ответов бирж (чистые функции, покрыты тестами) ----------

def parse_bybit_book(j):
    if j.get("retCode") != 0:
        raise MarketError("retCode")
    r = j["result"]
    return {"source": "Bybit", "bids": pairs(r["b"]), "asks": pairs(r["a"])}


def parse_bitget_book(j):
    d = j["data"]
    return {"source": "Bitget", "bids": pairs(d["bids"]), "asks": pairs(d["asks"])}


def parse_bybit_ticker(j):
    if j.get("retCode") != 0:
        raise MarketError("retCode")
    t = j["result"]["list"][0]
    return {"last": num(t["lastPrice"]), "funding": num(t.get("fundingRate") or 0),
            "change24h": num(t.get("price24hPcnt") or 0) * 100}


def parse_bitget_ticker(j):
    t = j["data"][0]
    return {"last": num(t["lastPr"]), "funding": num(t.get("fundingRate") or 0),
            "change24h": num(t.get("change24h") or 0) * 100}


def candle(t, o, h, l, c, v):
    return {"t": int(t), "o": num(o), "h": num(h), "l": num(l), "c": num(c), "v": num(v)}


def parse_bybit_candles(j):
    if j.get("retCode") != 0:
        raise MarketError("retCode")
    rows = [candle(*c[:6]) for c in j["result"]["list"]]
    return sorted(rows, key=lambda c: c["t"])


def parse_bitget_candles(j):
    return sorted((candle(*c[:6]) for c in j["data"]), key=lambda c: c["t"])


def _rule(symbol, base, tick, step, min_qty, min_notional, turnover):
    tick, step, min_qty = num(tick), num(step), num(min_qty)
    if tick <= 0 or step <= 0 or min_qty <= 0:
        return None
    return {"symbol": symbol, "base": base, "tick": tick, "step": step, "min_qty": min_qty,
            "min_notional": num(min_notional) if min_notional else D(5), "turnover": turnover}


def parse_bybit_catalog(instruments, tickers):
    if instruments.get("retCode") != 0:
        raise MarketError("retCode")
    turn = {}
    for t in ((tickers or {}).get("result") or {}).get("list", []):
        try:
            turn[t["symbol"]] = num(t.get("turnover24h") or 0)
        except (KeyError, MarketError):
            pass
    out = []
    for i in instruments["result"].get("list", []):
        if (i.get("quoteCoin") != "USDT" or i.get("status") != "Trading"
                or i.get("contractType") != "LinearPerpetual"):
            continue
        try:
            row = _rule(i["symbol"], i.get("baseCoin", ""), i["priceFilter"]["tickSize"],
                        i["lotSizeFilter"]["qtyStep"], i["lotSizeFilter"]["minOrderQty"],
                        i["lotSizeFilter"].get("minNotionalValue"), turn.get(i["symbol"], D(0)))
        except (KeyError, MarketError):
            continue
        if row:
            out.append(row)
    if not out:
        raise MarketError("empty catalog")
    return sorted(out, key=lambda r: r["turnover"], reverse=True)


def parse_bitget_catalog(contracts, tickers):
    turn = {}
    for t in ((tickers or {}).get("data") or []):
        try:
            turn[t["symbol"]] = num(t.get("quoteVolume") or t.get("usdtVolume") or 0)
        except (KeyError, MarketError):
            pass
    out = []
    for c in contracts.get("data") or []:
        if c.get("quoteCoin") != "USDT" or not c.get("symbol"):
            continue
        try:
            place = int(c.get("pricePlace") or 0)
            tick = num(c["priceEndStep"]) / (D(10) ** place)
            row = _rule(c["symbol"], c.get("baseCoin", ""), tick, c["sizeMultiplier"], c["minTradeNum"],
                        c.get("minTradeUSDT"), turn.get(c["symbol"], D(0)))
        except (KeyError, ValueError, MarketError):
            continue
        if row:
            out.append(row)
    if not out:
        raise MarketError("empty catalog")
    return sorted(out, key=lambda r: r["turnover"], reverse=True)


# ---------- шлюз ----------

class Market:
    def __init__(self, fetch_json=None):
        self._fetch = fetch_json or self._http_json
        self._client = None
        self._memo = {}
        self._inflight = {}
        self._next_slot = 0.0

    async def _http_json(self, url):
        import httpx
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=7.0, follow_redirects=False,
                                             limits=httpx.Limits(max_connections=8),
                                             headers={"accept": "application/json"})
        r = await self._client.get(url)
        r.raise_for_status()
        return r.json()

    async def _get(self, url):
        loop = asyncio.get_running_loop()
        now = loop.time()
        at = max(now, self._next_slot)
        self._next_slot = at + MIN_GAP
        if at > now:
            await asyncio.sleep(at - now)
        try:
            data = await self._fetch(url)
        except Exception as exc:
            raise MarketError("Bybit unavailable") from exc
        if not isinstance(data, dict):
            raise MarketError("unexpected response")
        return data

    async def _cached(self, key, ttl, load):
        hit = self._memo.get(key)
        if hit and time.monotonic() - hit[0] < ttl:
            return hit[1]
        pending = self._inflight.get(key)
        if pending is not None:
            return await asyncio.shield(pending)
        task = asyncio.ensure_future(load())
        self._inflight[key] = task
        try:
            value = await task
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            raise MarketError("invalid Bybit response") from exc
        finally:
            self._inflight.pop(key, None)
        if len(self._memo) > MAX_CACHE:
            self._memo.clear()
        self._memo[key] = (time.monotonic(), value)
        return value

    async def _book(self, symbol):
        data = await self._get(f"https://api.bybit.com/v5/market/orderbook?category=linear&symbol={symbol}&limit=50")
        book = parse_bybit_book(data)
        book["ts"] = int(data["result"].get("ts") or 0)
        return book

    async def _ticker(self, symbol):
        data = await self._get(f"https://api.bybit.com/v5/market/tickers?category=linear&symbol={symbol}")
        return {**parse_bybit_ticker(data), "ticker_ts": int(data.get("time") or 0)}

    async def snapshot(self, symbol):
        """Стакан + последняя цена. ts — время самого раннего компонента на бирже, по нему движок отсекает устаревшие цены."""
        self._check(symbol)

        async def load():
            book, tick = await asyncio.gather(self._book(symbol), self._ticker(symbol))
            if tick["last"] <= 0 or not book["bids"] or not book["asks"]:
                raise MarketError("PRICE_UNAVAILABLE")
            stamp = min(book["ts"], tick["ticker_ts"])
            if not 0 <= int(time.time() * 1000) - stamp <= 5000:
                raise MarketError("stale Bybit quote")
            return {**book, **tick, "ts": stamp}
        return await self._cached(f"snap:{symbol}", TTL["snapshot"], load)

    async def candles(self, symbol, interval="15m", limit=200, start_ms=None):
        self._check(symbol)
        if interval not in INTERVALS:
            raise MarketError("bad interval")
        limit = max(1, min(int(limit), 1000))
        by, bg = INTERVALS[interval]
        bucket = (start_ms // INTERVAL_MS[interval]) if start_ms else 0

        async def load():
            try:
                url = (f"https://api.bybit.com/v5/market/kline?category=linear&symbol={symbol}"
                       f"&interval={by}&limit={limit}" + (f"&start={int(start_ms)}" if start_ms else ""))
                return parse_bybit_candles(await self._get(url))
            except Exception as exc:
                raise MarketError("Bybit candles unavailable") from exc
        return await self._cached(f"kline:{symbol}:{interval}:{limit}:{bucket}", TTL["candles"], load)

    async def catalog(self):
        async def load():
            try:
                ins, tk = await asyncio.gather(
                    self._get("https://api.bybit.com/v5/market/instruments-info?category=linear&limit=1000"),
                    self._get("https://api.bybit.com/v5/market/tickers?category=linear"))
                return {"source": "Bybit", "list": parse_bybit_catalog(ins, tk)}
            except Exception as exc:
                raise MarketError("Bybit catalog unavailable") from exc
        return await self._cached("catalog", TTL["catalog"], load)

    async def rules(self, symbol):
        self._check(symbol)
        return next((r for r in (await self.catalog())["list"] if r["symbol"] == symbol), None)

    async def top_symbols(self, limit=12):
        return [r["symbol"] for r in (await self.catalog())["list"][:limit]]

    @staticmethod
    def _check(symbol):
        if not isinstance(symbol, str) or not SYMBOL_RE.fullmatch(symbol):
            raise MarketError("bad symbol")


market = Market()
