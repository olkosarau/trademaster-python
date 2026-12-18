"""Walk a snapshot supplied best price first (asks for buys, bids for sells)."""
from decimal import Decimal, localcontext
from typing import Iterable


def fill_market(levels: Iterable[tuple[Decimal, Decimal]], qty: Decimal):
    if qty <= 0:
        raise ValueError("INVALID_QUANTITY")
    remaining = qty
    fills = []
    cost = Decimal(0)
    with localcontext() as ctx:
        ctx.prec = 80
        for price, size in levels:
            if min(price, size) <= 0:
                raise ValueError("INVALID_BOOK")
            take = min(remaining, size)
            fills.append((price, take))
            cost += price * take
            remaining -= take
            if remaining == 0:
                return cost / qty, fills
    raise ValueError("INSUFFICIENT_LIQUIDITY")
