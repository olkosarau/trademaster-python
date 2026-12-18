from dataclasses import dataclass
from decimal import Decimal
from typing import Iterable

from .risk import Side


@dataclass(frozen=True)
class Candle:
    time_ms: int
    opening: Decimal
    high: Decimal
    low: Decimal


@dataclass(frozen=True)
class Exit:
    reason: str
    price: Decimal
    time_ms: int


def find_exit(candles: Iterable[Candle], side: Side, opened_ms: int,
              stop: Decimal | None, target: Decimal | None,
              liquidation: Decimal | None, interval_ms: int = 60_000) -> Exit | None:
    """Replay OHLC bars; timestamps denote the start of an aligned UTC interval."""
    if interval_ms <= 0 or side not in ("Buy", "Sell"):
        raise ValueError("Invalid interval or side")
    first = -(-opened_ms // interval_ms) * interval_ms
    buy = side == "Buy"
    levels = [(reason, level) for reason, level in (("sl", stop), ("liquidation", liquidation))
              if level is not None and level > 0]
    levels.sort(key=lambda item: item[1], reverse=buy)
    for bar in sorted((bar for bar in candles if bar.time_ms >= first), key=lambda bar: bar.time_ms):
        for reason, level in levels:
            hit = bar.low <= level if buy else bar.high >= level
            if hit:
                price = min(bar.opening, level) if buy else max(bar.opening, level)
                return Exit(reason, price, bar.time_ms)
        if target is not None and target > 0 and (bar.high >= target if buy else bar.low <= target):
            return Exit("tp", target, bar.time_ms)
    return None
